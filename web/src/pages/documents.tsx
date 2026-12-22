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
import { DocumentsApiError, fetchVaultHealth, isNotReadyError, restoreDocument } from './documentsApi'
import {
  DOCUMENT_CATEGORIES,
  EXPIRY_WINDOWS,
  REVIEW_FILTERS,
  TRASH_RETENTION_DAYS,
  UPLOAD_ACCEPT,
  type DocumentListItem,
  type DocumentSummary,
  type DocumentUrlFilters,
  type DocumentView,
  type PurgeReceipt,
  categoryLabel,
  countActiveFilters,
  defaultTaxYear,
  documentTitle,
  expiryWindowLabel,
  filterParamChanges,
  hasAnyQueryOrFilter,
  mimeLabel,
  parseDocumentView,
  parseUrlFilters,
  reviewFilterLabel,
  stateLabel,
  stateTone,
  validateTaxYearInput,
} from './documentsTypes'
import { DocumentDetailPane } from './documents/DocumentDetailPane'
import { TaxView } from './documents/TaxView'
import { UploadPanel } from './documents/UploadPanel'
import { type VaultBlockedReason, VaultStatusState } from './documents/VaultStatusState'
import { useDocumentDraftStore } from './documents/useDocumentDraft'
import { useDocumentsList } from './documents/useDocumentsList'
import { useDocumentUploads } from './documents/useDocumentUploads'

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

function viewDescription(view: DocumentView): string {
  if (view === 'tax') {
    return 'Annual tax review · lists documents assigned to this year for streamed ZIP export (no-store).'
  }
  if (view === 'trash') {
    return `Encrypted trash · items stay recoverable for ${TRASH_RETENTION_DAYS} days before automatic purge.`
  }
  return 'Encrypted local vault · local OCR · up to 10 files (25 MiB max each).'
}

function seedTaxYearValue(filterTaxYear: string, lastTaxYear: string | null): string {
  if (filterTaxYear && validateTaxYearInput(filterTaxYear).year !== null) return filterTaxYear
  return lastTaxYear ?? String(defaultTaxYear())
}

export function Component() {
  const queryClient = useQueryClient()
  const params = useUrlParams()
  const filters = useMemo(() => parseUrlFilters(params), [params])
  const view = useMemo(() => parseDocumentView(params), [params])
  const mainRef = useRef<HTMLElement>(null)
  const fileInputRef = useRef<HTMLInputElement>(null)
  const uploadButtonRef = useRef<HTMLButtonElement>(null)
  const lastTaxYearRef = useRef<string | null>(null)
  const taxYearInputId = useId()

  useEffect(() => {
    if (view !== 'tax') return
    const rawYear = (params.get('year') ?? '').trim()
    if (!rawYear) {
      void setUrlParams({ view: 'tax', year: String(defaultTaxYear()) }, { push: false })
      return
    }
    if (validateTaxYearInput(rawYear).year !== null) {
      lastTaxYearRef.current = rawYear
    }
  }, [view, params])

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

  const draftStore = useDocumentDraftStore()

  // Clear in-memory decrypted drafts if the vault transitions out of ready.
  useEffect(() => {
    if (blockedOverride !== null || (healthReadiness !== null && healthReadiness !== 'ready')) {
      draftStore.clearAll()
    }
  }, [blockedOverride, healthReadiness, draftStore])

  const handleVaultNotReady = useCallback((error: DocumentsApiError) => {
    if (error.code === 'setup_required') {
      setBlockedOverride({ reason: 'setup_required', message: error.message })
    } else if (error.code === 'key_unavailable') {
      setBlockedOverride({ reason: 'key_unavailable', message: error.message })
    } else if (error.code === 'vault_corrupted') {
      setBlockedOverride({ reason: 'vault_corrupted', message: error.message })
    }
  }, [])

  const list = useDocumentsList({
    filters,
    enabled: vaultReady && view !== 'tax',
    onVaultNotReady: handleVaultNotReady,
  })

  const refreshVaultAndTax = useCallback(() => {
    list.refreshList()
    void queryClient.invalidateQueries({ queryKey: ['documents', 'tax'] })
  }, [list, queryClient])

  const uploads = useDocumentUploads({
    onBatchAccepted: refreshVaultAndTax,
    onVaultNotReady: handleVaultNotReady,
  })

  const handleFileInputChange = (event: ChangeEvent<HTMLInputElement>) => {
    const files = event.target.files ? Array.from(event.target.files) : []
    event.target.value = ''
    uploads.enqueueFiles(files)
  }

  const handleDrop = (event: DragEvent<HTMLElement>) => {
    event.preventDefault()
    setDragging(false)
    if (!vaultReady) return
    uploads.enqueueFiles(Array.from(event.dataTransfer.files))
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
        <PageHeader title="Documents" description="Encrypted personal document vault." />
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
    return <VaultStatusState reason="setup_required" busy={healthQuery.isFetching} onRetry={recheckReadiness} />
  }

  if (healthReadiness === 'key_unavailable') {
    return <VaultStatusState reason="key_unavailable" busy={healthQuery.isFetching} onRetry={recheckReadiness} />
  }

  const activeFilterCount = countActiveFilters(filters)
  const hasSearch = Boolean(filters.q.trim())

  const handleTrashed = (summary: DocumentSummary) => {
    void setUrlParams(selectRow(params, null))
    refreshVaultAndTax()
    notice.undo('Moved document to trash (kept for 30 days).', {
      id: `doc-trash-${summary.id}`,
      duration: 6000,
      undo: () => {
        void restoreDocument(summary.id, summary.version).then(
          () => {
            refreshVaultAndTax()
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
    refreshVaultAndTax()
    notice.success('Restored document to vault.', {
      action: {
        label: 'Open',
        run: () => void setUrlParams({ view: null, year: null, trash: null, id: summary.id }, { push: true }),
      },
    })
  }

  const handlePurged = (receipt: PurgeReceipt) => {
    void setUrlParams(selectRow(params, null))
    refreshVaultAndTax()
    notice.success(receipt.backup_notice, { duration: 6000 })
  }

  const handleViewChange = (next: DocumentView) => {
    if (next === 'tax') {
      const seeded = seedTaxYearValue(filters.taxYear, lastTaxYearRef.current)
      void setUrlParams({ view: 'tax', trash: null, id: null, year: seeded }, { push: true })
      return
    }
    void setUrlParams(
      {
        view: null,
        year: null,
        trash: next === 'trash' ? 'true' : null,
        id: null,
      },
      { push: true },
    )
  }

  const handleOpenDocumentFromTax = (id: string) => {
    void setUrlParams({ view: null, year: null, trash: null, id }, { push: true })
  }

  const handleOpenVaultFromTax = () => {
    void setUrlParams(
      {
        view: null,
        year: null,
        trash: null,
        id: null,
        q: null,
        category: null,
        review: null,
        expiry: null,
        tax_year: null,
      },
      { push: true },
    )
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
      {list.candidatesTruncated && (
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
          description={viewDescription(view)}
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
        <div className="mt-2.5 flex flex-wrap items-center gap-2">
          <Segmented
            label="Documents view"
            name="documents-view"
            value={view}
            options={[
              { value: 'vault', label: 'Vault' },
              { value: 'tax', label: 'Tax' },
              { value: 'trash', label: 'Trash' },
            ]}
            onChange={handleViewChange}
          />
        </div>
      </div>

      <UploadPanel
        items={uploads.items}
        droppedCount={uploads.droppedCount}
        onRetry={uploads.retryItem}
        onOpenDocument={(id) => void setUrlParams({ view: null, year: null, trash: null, id }, { push: true })}
        onDismiss={uploads.dismiss}
      />

      {view === 'tax' ? (
        <TaxView
          params={params}
          enabled={vaultReady}
          onOpenDocument={handleOpenDocumentFromTax}
          onOpenVault={handleOpenVaultFromTax}
          onUploadClick={() => fileInputRef.current?.click()}
          onVaultNotReady={handleVaultNotReady}
        />
      ) : (
        <ListDetail
        items={list.items}
        backLabel="documents"
        backFocus={uploadButtonRef}
        toolbar={toolbar}
        busy={list.isFetching && !list.isLoading && list.items.length > 0 && !list.hasExtraPages}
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
            draftStore={draftStore}
            onChanged={refreshVaultAndTax}
            onTrashed={handleTrashed}
            onRestored={handleRestored}
            onPurged={handlePurged}
            onVaultNotReady={handleVaultNotReady}
          />
        )}
      >
        {list.isLoading && list.items.length === 0 && (
          <p className="list-note m-0 px-gutter py-4 font-mono text-xs text-muted" role="status">
            Loading documents…
          </p>
        )}

        {list.isError && !isNotReadyError(list.error) && (
          <div className="px-gutter py-3">
            <Note tone="danger" role="alert" className="my-0!">
              <p className="m-0 text-xs">
                {list.error instanceof DocumentsApiError ? list.error.message : 'Could not load documents.'}
              </p>
              <div className="mt-2">
                <Button onClick={() => void list.refetch()}>Retry</Button>
              </div>
            </Note>
          </div>
        )}

        {!list.isLoading && !list.isError && list.items.length === 0 && (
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

        {list.items.length > 0 && (
          <ListMore
            more={list.hasMore ? list.moreStatus : 'done'}
            label="Show more documents"
            loading="Loading more…"
            onLoad={() => void list.loadMore()}
          >
            <span className="font-mono text-2xs text-muted tabular-nums">
              {list.items.length.toLocaleString('en-US')} shown
            </span>
          </ListMore>
        )}
        </ListDetail>
      )}
    </main>
  )
}
