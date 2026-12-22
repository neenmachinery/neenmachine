import { useQuery, useQueryClient } from '@tanstack/react-query'
import { type ChangeEvent, type DragEvent, useCallback, useEffect, useId, useMemo, useRef, useState } from 'react'
import { FilterDisclosure } from '../FilterDisclosure'
import { ListDetail, ListMore } from '../ListDetail'
import { notice } from '../notice'
import { Ago } from '../Time'
import {
  Button,
  type ChoiceOption,
  Input,
  Note,
  PageHeader,
  SearchField,
  Segmented,
  Select,
  StatusBadge,
} from '../ui'
import { selectRow, setUrlParams, useUrlParams, useUrlSearch } from '../urlParams'
import {
  DocumentsApiError,
  fetchVaultHealth,
  isNotReadyError,
  listDocuments,
  restoreDocument,
  uploadDocument,
} from './documentsApi'
import {
  DEFAULT_LIST_LIMIT,
  DOCUMENT_CATEGORIES,
  EXPIRY_WINDOWS,
  MAX_UPLOAD_SELECTION,
  REVIEW_FILTERS,
  TRASH_RETENTION_DAYS,
  UPLOAD_ACCEPT,
  type DocumentListItem,
  type DocumentListPage,
  type DocumentSummary,
  type DocumentUrlFilters,
  type PurgeReceipt,
  type UploadBatchItem,
  categoryLabel,
  clientUploadHint,
  countActiveFilters,
  documentTitle,
  expiryWindowLabel,
  filterParamChanges,
  hasAnyQueryOrFilter,
  mimeLabel,
  parseUrlFilters,
  reviewFilterLabel,
  stateLabel,
  stateTone,
} from './documentsTypes'
import { DocumentDetailPane } from './documents/DocumentDetailPane'
import { UploadPanel } from './documents/UploadPanel'
import { type VaultBlockedReason, VaultStatusState } from './documents/VaultStatusState'

const CATEGORY_FILTER_OPTIONS: ChoiceOption[] = [
  { value: '', label: 'All categories' },
  ...DOCUMENT_CATEGORIES.map((value) => ({ value, label: categoryLabel(value) })),
]

const REVIEW_FILTER_OPTIONS: ChoiceOption[] = [
  { value: '', label: 'All states' },
  ...REVIEW_FILTERS.map((value) => ({ value, label: reviewFilterLabel(value) })),
]

const EXPIRY_FILTER_OPTIONS: ChoiceOption[] = [
  { value: '', label: 'Any expiry' },
  ...EXPIRY_WINDOWS.map((value) => ({ value, label: expiryWindowLabel(value) })),
]

function relevantDateLabel(item: DocumentListItem): string | null {
  if (item.expiry_date) return `exp ${item.expiry_date}`
  if (item.tax_year !== null) return `tax ${item.tax_year}`
  if (item.issue_date) return `issued ${item.issue_date}`
  return null
}

function makeExternalId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return `web-${crypto.randomUUID()}`
  }
  return `web-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`
}

export function Component() {
  const queryClient = useQueryClient()
  const params = useUrlParams()
  const filters = useMemo(() => parseUrlFilters(params), [params])
  const selectedId = params.get('id')
  const mainRef = useRef<HTMLElement>(null)
  const fileInputRef = useRef<HTMLInputElement>(null)
  const uploadButtonRef = useRef<HTMLButtonElement>(null)
  const taxYearInputId = useId()

  const [searchValue, setSearchValue] = useUrlSearch({ drop: [], trim: true })
  const [blockedOverride, setBlockedOverride] = useState<{ reason: VaultBlockedReason; message?: string } | null>(null)
  const [dragging, setDragging] = useState(false)
  const [taxYearDraft, setTaxYearDraft] = useState(filters.taxYear)

  // Sync tax year input with URL changes (e.g. Back/Forward or Clear filters).
  useEffect(() => {
    setTaxYearDraft(filters.taxYear)
  }, [filters.taxYear])

  // Check vault readiness before issuing any /documents/api/* calls.
  const healthQuery = useQuery({
    queryKey: ['documents', 'health'],
    queryFn: ({ signal }) => fetchVaultHealth(signal),
    gcTime: 0,
    retry: false,
  })

  const healthReadiness = healthQuery.data?.readiness ?? null
  const vaultReady = healthReadiness === 'ready' && blockedOverride === null

  // In-memory pagination state reset whenever URL filters change.
  const filterKey = useMemo(() => JSON.stringify(filters), [filters])
  const [extraPages, setExtraPages] = useState<DocumentListPage[]>([])
  const [moreStatus, setMoreStatus] = useState<string>('idle')

  useEffect(() => {
    setExtraPages([])
    setMoreStatus('idle')
  }, [filterKey])

  const listQuery = useQuery({
    queryKey: ['documents', 'list', filters],
    queryFn: ({ signal }) => listDocuments(filters, { limit: DEFAULT_LIST_LIMIT, signal }),
    enabled: vaultReady,
    gcTime: 0,
    retry: false,
    refetchInterval: (query) =>
      query.state.data?.items.some((item) => item.state === 'processing') ? 3000 : false,
  })

  // Handle mid-session vault readiness loss from list query.
  const handleVaultNotReady = useCallback((error: DocumentsApiError) => {
    if (error.code === 'setup_required') {
      setBlockedOverride({ reason: 'setup_required', message: error.message })
    } else if (error.code === 'key_unavailable') {
      setBlockedOverride({ reason: 'key_unavailable', message: error.message })
    } else if (error.code === 'vault_corrupted') {
      setBlockedOverride({ reason: 'vault_corrupted', message: error.message })
    }
  }, [])

  useEffect(() => {
    if (listQuery.error && isNotReadyError(listQuery.error)) {
      handleVaultNotReady(listQuery.error)
    }
  }, [listQuery.error, handleVaultNotReady])

  // Upload queue (in-memory only, serial 1-at-a-time, max 10 per selection).
  const [uploadItems, setUploadItems] = useState<UploadBatchItem[]>([])
  const [droppedUploads, setDroppedUploads] = useState(0)
  const uploadItemsRef = useRef<UploadBatchItem[]>([])
  uploadItemsRef.current = uploadItems
  const uploadRunningRef = useRef(false)
  const uploadAbortRef = useRef<AbortController | null>(null)

  useEffect(() => {
    return () => {
      uploadAbortRef.current?.abort()
    }
  }, [])

  const refreshList = useCallback(() => {
    setExtraPages([])
    setMoreStatus('idle')
    void queryClient.invalidateQueries({ queryKey: ['documents', 'list'] })
  }, [queryClient])

  const pumpUploads = useCallback(async () => {
    if (uploadRunningRef.current) return
    uploadRunningRef.current = true
    let anyAccepted = false
    try {
      while (true) {
        const next = uploadItemsRef.current.find((item) => item.status === 'queued')
        if (!next) break
        if (!next.mime) {
          setUploadItems((current) =>
            current.map((item) =>
              item.clientId === next.clientId
                ? { ...item, status: 'rejected', errorCode: 'unsupported_mime', message: 'Unsupported file type.' }
                : item,
            ),
          )
          continue
        }

        const controller = new AbortController()
        uploadAbortRef.current = controller
        setUploadItems((current) =>
          current.map((item) =>
            item.clientId === next.clientId ? { ...item, status: 'uploading', message: null, errorCode: null } : item,
          ),
        )

        try {
          const receipt = await uploadDocument(next.file, {
            mime: next.mime,
            externalId: next.externalId,
            signal: controller.signal,
          })
          anyAccepted = true
          setUploadItems((current) =>
            current.map((item) =>
              item.clientId === next.clientId
                ? {
                    ...item,
                    status: 'processing',
                    documentId: receipt.id,
                    errorCode: null,
                    message: 'Encrypted and queued for local OCR.',
                  }
                : item,
            ),
          )
        } catch (error) {
          if (controller.signal.aborted) break
          if (isNotReadyError(error)) {
            handleVaultNotReady(error)
          }
          const code = error instanceof DocumentsApiError ? error.code : 'upload_failed'
          const message =
            error instanceof DocumentsApiError ? error.message : 'Upload failed before the vault confirmed receipt.'
          setUploadItems((current) =>
            current.map((item) =>
              item.clientId === next.clientId
                ? { ...item, status: 'failed', errorCode: code, message }
                : item,
            ),
          )
        } finally {
          if (uploadAbortRef.current === controller) uploadAbortRef.current = null
        }
      }
    } finally {
      uploadRunningRef.current = false
      if (anyAccepted) {
        refreshList()
      }
    }
  }, [handleVaultNotReady, refreshList])

  const enqueueFiles = useCallback(
    (incoming: File[]) => {
      if (!incoming.length) return
      const accepted = incoming.slice(0, MAX_UPLOAD_SELECTION)
      const overflow = Math.max(0, incoming.length - MAX_UPLOAD_SELECTION)
      const batch: UploadBatchItem[] = accepted.map((file, index) => {
        const hint = clientUploadHint(file)
        const externalId = makeExternalId()
        return {
          clientId: `${externalId}-${index}`,
          label: file.name || `File ${index + 1}`,
          sizeBytes: file.size,
          mime: hint.mime,
          externalId,
          file,
          status: hint.rejection ? 'rejected' : 'queued',
          documentId: null,
          errorCode: hint.rejection?.code ?? null,
          message: hint.rejection?.message ?? null,
        }
      })
      setDroppedUploads(overflow)
      setUploadItems((current) => [...batch, ...current])
      queueMicrotask(() => void pumpUploads())
    },
    [pumpUploads],
  )

  const handleFileInputChange = (event: ChangeEvent<HTMLInputElement>) => {
    const files = event.target.files ? Array.from(event.target.files) : []
    event.target.value = ''
    enqueueFiles(files)
  }

  const handleRetryUpload = (clientId: string) => {
    setUploadItems((current) =>
      current.map((item) =>
        item.clientId === clientId && item.status === 'failed' && item.mime !== null
          ? { ...item, status: 'queued', errorCode: null, message: null }
          : item,
      ),
    )
    queueMicrotask(() => void pumpUploads())
  }

  const handleDrop = (event: DragEvent<HTMLElement>) => {
    event.preventDefault()
    setDragging(false)
    if (!vaultReady) return
    const files = Array.from(event.dataTransfer.files)
    enqueueFiles(files)
  }

  const updateFilters = useCallback(
    (patch: Partial<DocumentUrlFilters>, options?: { push?: boolean; dropSelection?: boolean }) => {
      const changes = filterParamChanges(patch)
      if (options?.dropSelection) changes.id = null
      void setUrlParams(changes, { push: options?.push })
    },
    [],
  )

  const clearAllFilters = useCallback(() => {
    setTaxYearDraft('')
    void setUrlParams(
      {
        q: null,
        category: null,
        review: null,
        expiry: null,
        tax_year: null,
      },
      { push: false },
    )
  }, [])

  const recheckReadiness = useCallback(() => {
    setBlockedOverride(null)
    void healthQuery.refetch()
  }, [healthQuery])

  // Render blocked/loading readiness states before rendering vault controls.
  if (blockedOverride) {
    return (
      <VaultStatusState
        reason={blockedOverride.reason}
        message={blockedOverride.message}
        busy={healthQuery.isFetching}
        onRetry={recheckReadiness}
      />
    )
  }

  if (healthQuery.isLoading && !healthQuery.data) {
    return (
      <main className="documents mx-auto box-border flex w-full max-w-data flex-col px-12 pt-6 pb-12 max-[900px]:px-5 max-[700px]:pt-3">
        <title>documents · neenmachine</title>
        <PageHeader
          title="Documents"
          description="Encrypted personal document vault."
        />
        <p className="mt-4 font-mono text-xs text-muted" role="status">
          Checking vault readiness…
        </p>
      </main>
    )
  }

  if (healthQuery.isError || !healthQuery.data) {
    return (
      <VaultStatusState
        reason="service_unavailable"
        message={
          healthQuery.error instanceof DocumentsApiError
            ? healthQuery.error.message
            : 'Cannot reach the documents service right now. Check service status and retry.'
        }
        busy={healthQuery.isFetching}
        onRetry={recheckReadiness}
      />
    )
  }

  if (healthReadiness === 'setup_required') {
    return (
      <VaultStatusState
        reason="setup_required"
        busy={healthQuery.isFetching}
        onRetry={recheckReadiness}
      />
    )
  }

  if (healthReadiness === 'key_unavailable') {
    return (
      <VaultStatusState
        reason="key_unavailable"
        busy={healthQuery.isFetching}
        onRetry={recheckReadiness}
      />
    )
  }

  const firstPage = listQuery.data ?? null
  const allPages = firstPage ? [firstPage, ...extraPages] : []
  const items: DocumentListItem[] = []
  const seenIds = new Set<string>()
  for (const page of allPages) {
    for (const item of page.items) {
      if (!seenIds.has(item.id)) {
        seenIds.add(item.id)
        items.push(item)
      }
    }
  }
  const lastPage = allPages.at(-1) ?? null
  const hasMore = Boolean(lastPage?.has_more && lastPage.next_cursor)
  const candidatesTruncated = Boolean(firstPage?.candidates_truncated)
  const activeFilterCount = countActiveFilters(filters)
  const hasSearch = Boolean(filters.q.trim())

  async function handleLoadMore() {
    if (!lastPage?.next_cursor || moreStatus === 'loading') return
    const currentFilterKey = filterKey
    setMoreStatus('loading')
    try {
      const next = await listDocuments(filters, { cursor: lastPage.next_cursor, limit: DEFAULT_LIST_LIMIT })
      if (currentFilterKey !== filterKey) return
      setExtraPages((current) => [...current, next])
      setMoreStatus('idle')
    } catch (error) {
      if (isNotReadyError(error)) {
        handleVaultNotReady(error)
        return
      }
      setMoreStatus(error instanceof DocumentsApiError ? error.message : 'Could not load more documents.')
    }
  }

  const handleTrashed = (summary: DocumentSummary) => {
    void setUrlParams(selectRow(params, null))
    refreshList()
    notice.undo('Moved document to trash (kept for 30 days).', {
      id: `doc-trash-${summary.id}`,
      duration: 6000,
      undo: () => {
        void restoreDocument(summary.id, summary.version).then(
          () => {
            refreshList()
            notice.success('Restored document from trash.')
          },
          (error) => {
            notice.error(error instanceof DocumentsApiError ? error.message : 'Could not undo trash.')
          },
        )
      },
    })
  }

  const handleRestored = (summary: DocumentSummary) => {
    void setUrlParams({ id: null, trash: null }, { push: false })
    refreshList()
    notice.success('Restored document to vault.', {
      action: {
        label: 'Open',
        run: () => void setUrlParams({ trash: null, id: summary.id }, { push: true }),
      },
    })
  }

  const handlePurged = (receipt: PurgeReceipt) => {
    void setUrlParams(selectRow(params, null))
    refreshList()
    notice.success(receipt.backup_notice, { duration: 6000 })
  }

  const filterControls = (
    <FilterDisclosure
      label="Filter documents"
      activeCount={activeFilterCount}
      resultTarget={() => mainRef.current?.querySelector<HTMLElement>('.list-column [tabindex="0"]')}
    >
      <div className="flex flex-col gap-2.5">
        <div className="[&_.choice-trigger]:w-full [&_.choice-value]:flex-1 [&_.choice-value]:text-start">
          <Select
            label="Category"
            value={filters.category}
            active={Boolean(filters.category)}
            options={CATEGORY_FILTER_OPTIONS}
            onValueChange={(value) => updateFilters({ category: value as DocumentUrlFilters['category'] })}
            fit
          />
        </div>
        <div className="[&_.choice-trigger]:w-full [&_.choice-value]:flex-1 [&_.choice-value]:text-start">
          <Select
            label="Review"
            value={filters.review}
            active={Boolean(filters.review)}
            options={REVIEW_FILTER_OPTIONS}
            onValueChange={(value) => updateFilters({ review: value as DocumentUrlFilters['review'] })}
            fit
          />
        </div>
        <div className="[&_.choice-trigger]:w-full [&_.choice-value]:flex-1 [&_.choice-value]:text-start">
          <Select
            label="Expiry"
            value={filters.expiry}
            active={Boolean(filters.expiry)}
            options={EXPIRY_FILTER_OPTIONS}
            onValueChange={(value) => updateFilters({ expiry: value as DocumentUrlFilters['expiry'] })}
            fit
          />
        </div>
        <div className="flex flex-col gap-1">
          <label htmlFor={taxYearInputId} className="font-mono text-2xs text-muted">
            Tax year
          </label>
          <div className="flex items-center gap-1.5">
            <Input
              id={taxYearInputId}
              name="tax_year_filter"
              inputMode="numeric"
              autoComplete="off"
              spellCheck={false}
              maxLength={4}
              placeholder="e.g. 2025…"
              className="min-w-0 flex-1 border border-line-strong! bg-canvas!"
              value={taxYearDraft}
              onChange={(event) => {
                const digits = event.target.value.replace(/[^0-9]/g, '').slice(0, 4)
                setTaxYearDraft(digits)
                if (digits === '') updateFilters({ taxYear: '' })
                else if (digits.length === 4) updateFilters({ taxYear: digits })
              }}
            />
            {filters.taxYear && (
              <Button
                className="ghost"
                onClick={() => {
                  setTaxYearDraft('')
                  updateFilters({ taxYear: '' })
                }}
              >
                Clear
              </Button>
            )}
          </div>
        </div>
        {activeFilterCount > 0 && (
          <Button className="ghost filter-clear" onClick={clearAllFilters}>
            Clear all filters
          </Button>
        )}
      </div>
    </FilterDisclosure>
  )

  const toolbar = (
    <div className="documents-toolbar sticky top-0 z-[2] flex flex-col border-b border-line-soft bg-toolbar">
      <div className="flex flex-wrap items-center gap-2 px-gutter py-2">
        <div className="min-w-0 flex-1 basis-[12rem] [&_.search-field]:w-full">
          <SearchField
            value={searchValue}
            onChange={setSearchValue}
            label="Search documents"
            placeholder="Search all words…"
          />
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          {filterControls}
          <Segmented
            label="Vault scope"
            name="documents-scope"
            value={filters.trash ? 'trash' : 'active'}
            options={[
              { value: 'active', label: 'Vault' },
              { value: 'trash', label: 'Trash' },
            ]}
            onChange={(next) => updateFilters({ trash: next === 'trash' }, { push: true, dropSelection: true })}
          />
        </div>
      </div>
      {(activeFilterCount > 0 || hasSearch) && (
        <div className="flex flex-wrap items-center gap-1.5 border-t border-line-soft bg-canvas px-gutter py-1.5 font-mono text-2xs text-muted">
          <span>Active:</span>
          {hasSearch && <StatusBadge>all words: “{filters.q.trim()}”</StatusBadge>}
          {filters.category && <StatusBadge>category: {categoryLabel(filters.category)}</StatusBadge>}
          {filters.review && <StatusBadge>review: {reviewFilterLabel(filters.review)}</StatusBadge>}
          {filters.expiry && <StatusBadge>expiry: {expiryWindowLabel(filters.expiry)}</StatusBadge>}
          {filters.taxYear && <StatusBadge>tax year: {filters.taxYear}</StatusBadge>}
          <Button className="ghost filter-clear" onClick={clearAllFilters}>
            Clear
          </Button>
        </div>
      )}
      {candidatesTruncated && (
        <div className="border-t border-line-soft bg-canvas px-gutter py-2">
          <Note tone="warn" className="my-0!">
            <p className="m-0 text-xs">
              More than 1,000 documents matched these search words. Add another word or filter to narrow results.
            </p>
          </Note>
        </div>
      )}
    </div>
  )

  return (
    <main
      ref={mainRef}
      className="documents [.content>&]:mx-auto [.content>&]:flex [.content>&]:h-full [.content>&]:max-w-data [.content>&]:flex-col [.content>&]:p-0 [&_.list-detail]:min-h-0 [&_.list-detail]:flex-1 [&_.list-column]:h-full [&_.list-column]:overflow-auto [&_:is(.list-column,.detail-panel)]:box-border [&_:is(.list-column,.detail-panel)]:pb-[calc(var(--spacing-notice-action)+42px+env(safe-area-inset-bottom))] [&_.panel-bar]:justify-start [&_.panel-bar_.button]:min-h-(--spacing-target-coarse) [&_.panel-bar_.button]:min-w-(--spacing-target-coarse) [&_.rows>.row]:grid-cols-[minmax(0,1fr)] [&_.rows>.row:nth-child(odd):not([data-current],[data-picked])]:bg-stripe [@media(hover:hover)_and_(pointer:fine)]:[&_.rows>.row:not([data-current],[data-picked]):hover]:bg-hover [&_.rows>.row>[data-id]]:min-w-0 [&_.rows>.row>[data-id]]:items-start [&_.rows>.row>[data-id]]:py-2"
      data-dragging={dragging || undefined}
      onDragOver={(event) => {
        event.preventDefault()
        if (!dragging) setDragging(true)
      }}
      onDragLeave={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setDragging(false)
      }}
      onDrop={handleDrop}
    >
      <title>documents · neenmachine</title>

      <div className="shrink-0 border-b border-line-soft px-gutter pt-4 pb-3 max-[700px]:pt-3">
        <PageHeader
          title="Documents"
          description={
            filters.trash
              ? `Encrypted trash · items stay recoverable for ${TRASH_RETENTION_DAYS} days before automatic purge.`
              : 'Encrypted local vault · local OCR · up to 10 files (25 MiB max each).'
          }
          action={
            <div className="flex items-center gap-2">
              <input
                ref={fileInputRef}
                type="file"
                multiple
                accept={UPLOAD_ACCEPT}
                aria-label="Choose documents to upload"
                className="sr-only"
                tabIndex={-1}
                onChange={handleFileInputChange}
              />
              <Button
                ref={uploadButtonRef}
                className="primary"
                onClick={() => fileInputRef.current?.click()}
              >
                Upload
              </Button>
            </div>
          }
        />
      </div>

      <UploadPanel
        items={uploadItems}
        droppedCount={droppedUploads}
        onRetry={handleRetryUpload}
        onOpenDocument={(id) => void setUrlParams({ trash: null, id }, { push: true })}
        onDismiss={() => {
          setUploadItems([])
          setDroppedUploads(0)
        }}
      />

      <ListDetail
        items={items}
        backLabel="documents"
        backFocus={uploadButtonRef}
        toolbar={toolbar}
        busy={listQuery.isFetching && !listQuery.isLoading && items.length > 0 && !extraPages.length}
        href={() => null}
        title={(item) => {
          const dateHint = relevantDateLabel(item)
          return (
            <div className="flex min-w-0 flex-1 flex-col gap-1">
              <div className="flex min-w-0 flex-wrap items-baseline gap-x-2 gap-y-0.5">
                <span className="min-w-0 wrap-anywhere font-mono text-sm/[1.4] text-fg">
                  {documentTitle(item)}
                </span>
                <StatusBadge tone={stateTone(item.state)}>{stateLabel(item.state)}</StatusBadge>
              </div>
              <div className="flex min-w-0 flex-wrap items-center gap-x-2.5 gap-y-0.5 font-mono text-2xs text-muted">
                <span>{categoryLabel(item.category)}</span>
                {dateHint && <span className="tabular-nums">{dateHint}</span>}
                <span>{mimeLabel(item.mime)}</span>
                <span>{item.source_kind}</span>
                <Ago iso={item.updated_at} />
              </div>
              {item.snippet && (
                <p className="m-0 font-mono text-2xs/[1.45] text-muted wrap-anywhere">
                  {item.snippet.truncated_start ? '…' : ''}
                  {item.snippet.text}
                  {item.snippet.truncated_end ? '…' : ''}
                </p>
              )}
            </div>
          )
        }}
        meta={() => null}
        panel={(id, item) => (
          <DocumentDetailPane
            key={id}
            docId={id}
            listItem={item}
            onChanged={refreshList}
            onTrashed={handleTrashed}
            onRestored={handleRestored}
            onPurged={handlePurged}
            onVaultNotReady={handleVaultNotReady}
          />
        )}
      >
        {listQuery.isLoading && items.length === 0 && (
          <p className="list-note m-0 px-gutter py-4 font-mono text-xs text-muted" role="status">
            Loading documents…
          </p>
        )}

        {listQuery.isError && !isNotReadyError(listQuery.error) && (
          <div className="px-gutter py-3">
            <Note tone="danger" role="alert" className="my-0!">
              <p className="m-0 text-xs">
                {listQuery.error instanceof DocumentsApiError
                  ? listQuery.error.message
                  : 'Could not load documents.'}
              </p>
              <div className="mt-2">
                <Button onClick={() => void listQuery.refetch()}>
                  Retry
                </Button>
              </div>
            </Note>
          </div>
        )}

        {!listQuery.isLoading && !listQuery.isError && items.length === 0 && (
          <div className="px-gutter py-6">
            {hasAnyQueryOrFilter(filters) ? (
              <div className="flex max-w-reading flex-col items-start gap-2.5">
                <p className="m-0 font-mono text-sm text-fg">No documents match these filters.</p>
                {hasSearch && (
                  <p className="m-0 font-mono text-xs text-muted">
                    Search matches exact normalized words (all words required). Try fewer words or clear filters.
                  </p>
                )}
                <Button onClick={clearAllFilters}>Clear filters</Button>
              </div>
            ) : filters.trash ? (
              <p className="m-0 max-w-reading font-mono text-sm text-muted">
                Trash is empty. Trashed documents stay encrypted here for {TRASH_RETENTION_DAYS} days before automatic
                purge.
              </p>
            ) : (
              <div className="flex max-w-reading flex-col items-start gap-2.5">
                <p className="m-0 font-mono text-sm text-fg">No documents in the vault yet.</p>
                <p className="m-0 font-mono text-xs text-muted">
                  Upload a PDF or photo (JPEG, PNG, WebP, HEIC up to 25 MiB) to encrypt and index it locally.
                </p>
                <Button className="primary" onClick={() => fileInputRef.current?.click()}>
                  Upload documents
                </Button>
              </div>
            )}
          </div>
        )}

        {items.length > 0 && (
          <ListMore
            more={hasMore ? moreStatus : 'done'}
            label="Show more documents"
            loading="Loading more…"
            onLoad={() => void handleLoadMore()}
          >
            <span className="font-mono text-2xs text-muted tabular-nums">
              {items.length.toLocaleString('en-US')} shown{selectedId ? '' : ''}
            </span>
          </ListMore>
        )}
      </ListDetail>
    </main>
  )
}
