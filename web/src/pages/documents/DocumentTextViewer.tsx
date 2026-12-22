import { useLayoutEffect, useRef, useState } from 'react'
import { Button, Note, Select } from '../../ui'
import { DocumentsApiError, getDocumentText } from '../documentsApi'
import { DEFAULT_TEXT_LIMIT, type DocumentState, type DocumentTextRange } from '../documentsTypes'

type ReadyText = {
  status: 'ready'
  range: DocumentTextRange
  accumulated: string
  loadingMore: boolean
  moreError: string | null
}

type TextLoadState =
  | { status: 'loading' | 'aborted' }
  | ReadyText
  | { status: 'error'; message: string }

export function useDocumentText({
  docId,
  version,
  hasText,
}: {
  docId: string
  version: number
  hasText: boolean
}) {
  const [pageSelection, setPageSelection] = useState({ docId, page: 'all' })
  const selectedPage = pageSelection.docId === docId ? pageSelection.page : 'all'
  const setSelectedPage = (page: string) => {
    setPageSelection((current) => current.docId === docId && current.page === page ? current : { docId, page })
  }

  const [reloadKey, setReloadKey] = useState(0)
  const [loadState, setLoadState] = useState<TextLoadState>({ status: hasText ? 'loading' : 'aborted' })
  const continueRef = useRef<((shown: TextLoadState) => Promise<void>) | null>(null)

  // Retire the previous reader before the new selection can paint or accept input.
  useLayoutEffect(() => {
    setPageSelection((current) => current.docId === docId ? current : { docId, page: 'all' })
    if (!hasText) {
      setLoadState({ status: 'aborted' })
      return
    }

    const controller = new AbortController()
    const { signal } = controller
    const page = selectedPage === 'all' ? null : Number(selectedPage)
    let current: TextLoadState = { status: 'loading' }
    setLoadState(current)

    function publish(next: TextLoadState) {
      if (signal.aborted) return // Cleanup replaced this reader or removed it from the UI.
      current = next
      setLoadState(next)
    }

    async function loadRange(offset: number, base?: ReadyText) {
      try {
        const range = await getDocumentText(docId, { page, offset, limit: DEFAULT_TEXT_LIMIT, signal })
        if (signal.aborted) return
        if (
          range.document_id !== docId || range.page !== page || range.offset !== offset ||
          (base ? range.version !== base.range.version : range.version < version) ||
          (range.has_more && (range.next_offset === null || range.next_offset <= offset))
        ) {
          // The service can change versions without a new detail render. Do not reuse
          // the old prefix or cursor. Retry text starts at offset zero.
          publish({ status: 'error', message: 'Extracted text changed or could not be continued. Retry text to reload it.' })
          return
        }
        publish({
          status: 'ready',
          range,
          accumulated: `${base?.accumulated ?? ''}${range.text ?? ''}`,
          loadingMore: false,
          moreError: null,
        })
      } catch (error: unknown) {
        const message = error instanceof DocumentsApiError
          ? error.message
          : base ? 'Could not load more OCR text.' : 'Could not load extracted OCR text.'
        publish(base
          ? { ...base, loadingMore: false, moreError: message }
          : { status: 'error', message })
      }
    }

    continueRef.current = async (shown) => {
      // Only the currently published prefix may advance. Claim it synchronously,
      // before React paints the busy button, so repeated clicks cannot use its cursor.
      if (shown !== current || current.status !== 'ready' || current.loadingMore || !current.range.has_more) return
      const base = current
      const offset = base.range.next_offset
      if (offset === null) return // loadRange only publishes advancing cursors.
      publish({ ...base, loadingMore: true, moreError: null })
      await loadRange(offset, base)
    }
    void loadRange(0)
    return () => {
      continueRef.current = null
      controller.abort()
    }
  }, [docId, version, hasText, selectedPage, reloadKey])

  return {
    selectedPage,
    setSelectedPage,
    loadState,
    loadMore: async () => { await continueRef.current?.(loadState) },
    retry: () => setReloadKey((n) => n + 1),
  }
}

export function DocumentTextViewer({
  docId,
  version,
  docState,
  hasText,
  pageCountHint,
}: {
  docId: string
  version: number
  docState: DocumentState
  hasText: boolean
  pageCountHint: number | null
}) {
  const { selectedPage, setSelectedPage, loadState, loadMore, retry } = useDocumentText({
    docId,
    version,
    hasText,
  })

  const totalPages = loadState.status === 'ready' ? loadState.range.page_count : (pageCountHint ?? 0)
  const pageOptions = totalPages > 1
    ? [
        { value: 'all', label: `All pages (${totalPages})` },
        ...Array.from({ length: totalPages }, (_, index) => ({
          value: String(index + 1),
          label: `Page ${index + 1}`,
        })),
      ]
    : []
  const currentPageNum = selectedPage === 'all' ? null : Number(selectedPage)

  return (
    <section className="mt-6" aria-labelledby={`ocr-heading-${docId}`}>
      <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
        <h3 id={`ocr-heading-${docId}`} className="m-0 font-mono text-sm font-medium text-fg">
          Extracted text
        </h3>
        {hasText && totalPages > 1 && (
          <div className="flex flex-wrap items-center gap-1.5">
            <Select
              label="Page"
              value={selectedPage}
              options={pageOptions}
              onValueChange={setSelectedPage}
              fit
            />
            {currentPageNum !== null && (
              <>
                <Button
                  className="ghost"
                  disabled={currentPageNum <= 1}
                  onClick={() => setSelectedPage(String(Math.max(1, currentPageNum - 1)))}
                >
                  Prev
                </Button>
                <Button
                  className="ghost"
                  disabled={currentPageNum >= totalPages}
                  onClick={() => setSelectedPage(String(Math.min(totalPages, currentPageNum + 1)))}
                >
                  Next
                </Button>
              </>
            )}
          </div>
        )}
      </div>

      {!hasText && (
        <p className="m-0 font-mono text-xs text-muted">
          {docState === 'processing'
            ? 'Local OCR is still running. Extracted text will appear once processing finishes.'
            : docState === 'failed'
              ? 'No OCR text was extracted because local processing failed. You can still edit metadata or download the original.'
              : 'No extracted text is stored for this document.'}
        </p>
      )}

      {hasText && loadState.status === 'loading' && (
        <p className="m-0 font-mono text-xs text-muted" role="status">
          Loading extracted text…
        </p>
      )}

      {hasText && loadState.status === 'error' && (
        <Note tone="danger" role="alert" className="my-2!">
          <p className="m-0 text-xs">{loadState.message}</p>
          <div className="mt-2">
            <Button onClick={retry}>
              Retry text
            </Button>
          </div>
        </Note>
      )}

      {hasText && loadState.status === 'ready' && (
        <div className="flex flex-col gap-2">
          <p className="m-0 font-mono text-2xs text-muted tabular-nums">
            {loadState.accumulated.length.toLocaleString('en-US')} of{' '}
            {loadState.range.total_chars.toLocaleString('en-US')} chars shown
            {totalPages > 0 ? ` · ${totalPages} ${totalPages === 1 ? 'page' : 'pages'}` : ''}
            {loadState.range.truncated ? ' · OCR text truncated at local limit' : ''}
          </p>
          {loadState.accumulated ? (
            <pre className="m-0 max-h-[28rem] overflow-y-auto border border-line-strong bg-code-bg px-3 py-2.5 font-mono text-xs/[1.55] text-code-fg whitespace-pre-wrap wrap-anywhere">
              {loadState.accumulated}
            </pre>
          ) : (
            <p className="m-0 font-mono text-xs text-muted">This page has no extracted text.</p>
          )}
          {loadState.moreError && (
            <p className="m-0 font-mono text-xs text-danger" role="alert">
              {loadState.moreError}
            </p>
          )}
          {loadState.range.has_more && (
            <div>
              <Button className="ghost" busy={loadState.loadingMore} onClick={() => void loadMore()}>
                {loadState.loadingMore ? 'Loading more…' : 'Load more text'}
              </Button>
            </div>
          )}
        </div>
      )}
    </section>
  )
}
