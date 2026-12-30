import { useQueryClient } from '@tanstack/react-query'
import { type ChangeEvent, type DragEvent, useCallback, useEffect, useId, useMemo, useRef, useState } from 'react'
import { FilterDisclosure } from '../FilterDisclosure'
import { ListDetail, ListMore } from '../ListDetail'
import { notice } from '../notice'
import { Button, type ChoiceOption, ContentHeader, Input, SearchField, Segmented, Select } from '../ui'
import { selectRow, setUrlParams, useUrlParams, useUrlSearch } from '../urlParams'
import { DocumentsApiError, restoreDocument } from './documentsApi'
import {
  DOCUMENT_CATEGORIES,
  EXPIRY_WINDOWS,
  MAX_UPLOAD_BYTES,
  MAX_UPLOAD_SELECTION,
  REVIEW_FILTERS,
  UPLOAD_ACCEPT,
  type DocumentListItem,
  type DocumentSummary,
  type DocumentUrlFilters,
  type DocumentView,
  categoryLabel,
  countActiveFilters,
  defaultTaxYear,
  documentTitle,
  expiryWindowLabel,
  filterParamChanges,
  hasAnyQueryOrFilter,
  parseDocumentView,
  parseUrlFilters,
  reviewFilterLabel,
  validateTaxYearInput,
} from './documentsTypes'
import { DocumentDetailPane } from './documents/DocumentDetailPane'
import { TaxView } from './documents/TaxView'
import { UploadPanel } from './documents/UploadPanel'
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

const VIEW_TITLES: Record<DocumentView, string> = { vault: 'Documents', tax: 'Tax', trash: 'Trash' }

// A row names only a problem the operator can act on; routine states stay in the document.
function rowIssue(item: DocumentListItem): { text: string; tone: string } | null {
  if (item.state === 'failed') return { text: 'OCR failed', tone: 'text-danger' }
  if (item.state === 'needs_review') return { text: 'needs review', tone: 'text-orange' }
  return null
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
  const [taxYearDraft, setTaxYearDraft] = useState(filters.taxYear)

  // Sync tax year input with URL changes (e.g. Back/Forward or Clear filters).
  useEffect(() => {
    setTaxYearDraft(filters.taxYear)
  }, [filters.taxYear])

  const draftStore = useDocumentDraftStore()

  // A locked, unset, or unreadable vault drops in-memory decrypted drafts; each request shows its own failure.
  const handleVaultNotReady = useCallback(() => draftStore.clearAll(), [draftStore])

  const list = useDocumentsList({
    filters,
    enabled: view !== 'tax',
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
    if (view !== 'vault') return
    uploads.enqueueFiles(Array.from(event.dataTransfer.files))
  }

  const updateFilters = useCallback((patch: Partial<DocumentUrlFilters>) => {
    void setUrlParams(filterParamChanges(patch))
  }, [])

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

  const activeFilterCount = countActiveFilters(filters)
  // The applied Options filters stay in view beside search, not only as a count on the Options trigger.
  const appliedFilters = [
    filters.category && categoryLabel(filters.category),
    filters.review && reviewFilterLabel(filters.review),
    filters.expiry && expiryWindowLabel(filters.expiry),
    filters.taxYear && `tax year ${filters.taxYear}`,
  ].filter((part): part is string => Boolean(part))
  const hasSearch = Boolean(filters.q.trim())
  const listIds = useMemo(() => new Set(list.items.map((item) => item.id)), [list.items])

  const handleTrashed = (summary: DocumentSummary) => {
    void setUrlParams(selectRow(params, null))
    refreshVaultAndTax()
    notice.undo('Moved to trash.', {
      id: `doc-trash-${summary.id}`,
      duration: 6000,
      undo: () => {
        void restoreDocument(summary.id, summary.version).then(refreshVaultAndTax, (error) => {
          notice.error(error instanceof DocumentsApiError ? error.message : 'Could not undo trash.')
        })
      },
    })
  }

  const handleRestored = () => {
    void setUrlParams({ id: null }, { push: false })
    refreshVaultAndTax()
  }

  const handlePurged = () => {
    void setUrlParams(selectRow(params, null))
    refreshVaultAndTax()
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

  const openDocument = (id: string) => {
    void setUrlParams({ view: null, year: null, trash: null, id }, { push: true })
  }

  const options = (
    <FilterDisclosure
      name="options"
      label="Document options"
      activeCount={view === 'tax' ? 0 : activeFilterCount}
    >
      <div className="flex flex-col gap-2.5">
        <Segmented
          label="Documents view"
          name="documents-view"
          value={view}
          options={[
            { value: 'vault', label: 'Documents' },
            { value: 'tax', label: 'Tax' },
            { value: 'trash', label: 'Trash' },
          ]}
          onChange={handleViewChange}
        />
        {view === 'tax' ? (
          <Button
            className="ghost"
            onClick={() => void queryClient.invalidateQueries({ queryKey: ['documents', 'tax'] })}
          >
            Reload tax summary
          </Button>
        ) : (
          <>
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
              <Input
                id={taxYearInputId}
                name="tax_year_filter"
                inputMode="numeric"
                autoComplete="off"
                spellCheck={false}
                maxLength={4}
                placeholder="YYYY"
                className="min-w-0 border border-line-strong! bg-canvas!"
                value={taxYearDraft}
                onChange={(event) => {
                  const digits = event.target.value.replace(/[^0-9]/g, '').slice(0, 4)
                  setTaxYearDraft(digits)
                  if (digits === '') updateFilters({ taxYear: '' })
                  else if (digits.length === 4) updateFilters({ taxYear: digits })
                }}
              />
            </div>
          </>
        )}
      </div>
    </FilterDisclosure>
  )

  const toolbar = (
    <div className="documents-toolbar sticky top-0 z-[2] border-b border-line-soft bg-toolbar px-gutter py-2 [&_.search-field]:w-full">
      <SearchField value={searchValue} onChange={setSearchValue} label="Search documents" placeholder="Search documents…" />
      {appliedFilters.length > 0 && (
        <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1">
          <p className="m-0 min-w-0 font-mono text-2xs text-fg wrap-anywhere">{appliedFilters.join(' · ')}</p>
          <Button className="ghost" onClick={clearAllFilters}>
            Clear filters
          </Button>
        </div>
      )}
      {view === 'vault' && (
        <p className="m-0 mt-1.5 font-mono text-2xs text-muted">
          Upload up to {MAX_UPLOAD_SELECTION} files at a time, {MAX_UPLOAD_BYTES / (1024 * 1024)} MiB each.
        </p>
      )}
      {list.candidatesTruncated && (
        <p className="m-0 mt-1.5 font-mono text-2xs text-orange">
          Over 1,000 documents match. Add a word or filter to see them all.
        </p>
      )}
    </div>
  )

  const listError = list.isError ? (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5 px-gutter py-3" role="alert">
      <p className="m-0 min-w-0 font-mono text-xs text-danger wrap-anywhere">
        {list.error instanceof DocumentsApiError ? list.error.message : 'Could not load documents.'}
      </p>
      <Button busy={list.isFetching} onClick={() => void list.refetch()}>
        Retry
      </Button>
    </div>
  ) : null

  return (
    <main
      className="documents [.content>&]:mx-auto [.content>&]:flex [.content>&]:h-full [.content>&]:max-w-data [.content>&]:flex-col [.content>&]:p-0 [&_.list-detail]:min-h-0 [&_.list-detail]:flex-1 [&_.list-column]:h-full [&_.list-column]:overflow-auto [&_:is(.list-column,.detail-panel)]:box-border [&_:is(.list-column,.detail-panel)]:pb-[calc(var(--spacing-notice-action)+42px+env(safe-area-inset-bottom))] [&_.panel-bar]:justify-start [&_.panel-bar_.button]:min-h-(--spacing-target-coarse) [&_.panel-bar_.button]:min-w-(--spacing-target-coarse) [&_.rows>.row]:grid-cols-[minmax(0,1fr)] [&_.rows>.row:nth-child(odd):not([data-current],[data-picked])]:bg-stripe [@media(hover:hover)_and_(pointer:fine)]:[&_.rows>.row:not([data-current],[data-picked]):hover]:bg-hover [&_.rows>.row>[data-id]]:min-w-0 [&_.rows>.row>[data-id]]:items-center [&_.rows>.row>[data-id]]:py-2"
      onDragOver={(event) => event.preventDefault()}
      onDrop={handleDrop}
    >
      <title>documents · neenmachine</title>

      <div className="border-b border-line-soft pt-2.5 pb-1.5 max-[700px]:pt-1">
        <ContentHeader title={VIEW_TITLES[view]}>
          {view !== 'vault' && (
            <Button className="ghost" aria-label="Back to documents" onClick={() => handleViewChange('vault')}>
              Back
            </Button>
          )}
          {options}
          {view === 'vault' && (
            <>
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
              <Button ref={uploadButtonRef} className="primary" onClick={() => fileInputRef.current?.click()}>
                Upload
              </Button>
            </>
          )}
        </ContentHeader>
      </div>

      <UploadPanel
        items={uploads.items}
        droppedCount={uploads.droppedCount}
        listedIds={listIds}
        onRetry={uploads.retryItem}
        onOpenDocument={openDocument}
        onDismiss={uploads.dismiss}
      />

      {view === 'tax' ? (
        <TaxView params={params} enabled onOpenDocument={openDocument} onVaultNotReady={handleVaultNotReady} />
      ) : (
        <ListDetail
          items={list.items}
          backLabel="documents"
          backFocus={uploadButtonRef}
          toolbar={toolbar}
          busy={list.isFetching && !list.isLoading && list.items.length > 0 && !list.hasExtraPages}
          href={() => null}
          title={(item) => {
            const issue = rowIssue(item)
            return (
              <div className="flex min-w-0 flex-1 flex-col gap-1">
                <div className="flex min-w-0 flex-wrap items-baseline gap-x-2 gap-y-0.5">
                  <span className="min-w-0 wrap-anywhere font-mono text-sm/[1.4] text-fg">{documentTitle(item)}</span>
                  {issue && <span className={`font-mono text-2xs ${issue.tone}`}>{issue.text}</span>}
                </div>
                {hasSearch && item.snippet && (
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
            <div className="flex flex-col gap-2 px-gutter py-4" role="status" aria-busy="true">
              <span className="sr-only">Loading documents</span>
              {[0, 1, 2].map((n) => (
                <span key={n} aria-hidden="true" className="block h-4 w-2/3 bg-stripe" />
              ))}
            </div>
          )}

          {listError}

          {!list.isLoading && !list.isError && list.items.length === 0 && (
            <div className="flex flex-wrap items-center gap-x-3 gap-y-2 px-gutter py-5">
              {hasAnyQueryOrFilter(filters) ? (
                <>
                  <p className="m-0 font-mono text-sm text-fg">No documents match.</p>
                  {appliedFilters.length === 0 && <Button onClick={clearAllFilters}>Clear filters</Button>}
                </>
              ) : (
                <p className="m-0 font-mono text-sm text-muted">
                  {filters.trash ? 'Trash is empty.' : 'No documents yet.'}
                </p>
              )}
            </div>
          )}

          {list.items.length > 0 && (
            <ListMore
              more={list.hasMore ? list.moreStatus : 'done'}
              label="Show more documents"
              loading="Loading more…"
              onLoad={() => void list.loadMore()}
            />
          )}
        </ListDetail>
      )}
    </main>
  )
}
