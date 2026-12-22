import { useEffect, useRef, useState } from 'react'
import { Button, Note, Select } from '../../ui'
import { DocumentsApiError, getDocumentText } from '../documentsApi'
import { DEFAULT_TEXT_LIMIT, type DocumentState, type DocumentTextRange } from '../documentsTypes'

export type TextLoadState =
  | { status: 'loading' }
  | { status: 'ready'; range: DocumentTextRange; accumulated: string; loadingMore: boolean; moreError: string | null }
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
  const [pageSelection, setPageSelection] = useState<{ docId: string; page: string }>({ docId, page: 'all' })
  const selectedPage = pageSelection.docId === docId ? pageSelection.page : 'all'
  const setSelectedPage = (page: string) => setPageSelection({ docId, page })

  useEffect(() => {
    setPageSelection((current) => (current.docId === docId ? current : { docId, page: 'all' }))
  }, [docId])

  const [reloadKey, setReloadKey] = useState(0)
  const [loadState, setLoadState] = useState<TextLoadState>({ status: 'loading' })

  const generationRef = useRef(0)
  const loadMoreAbortRef = useRef<AbortController | null>(null)

  useEffect(() => {
    generationRef.current += 1
    loadMoreAbortRef.current?.abort()
    loadMoreAbortRef.current = null
    if (!hasText) {
      return () => {
        generationRef.current += 1
        loadMoreAbortRef.current?.abort()
        loadMoreAbortRef.current = null
      }
    }
    const requestGen = generationRef.current
    const controller = new AbortController()
    const pageNum = selectedPage === 'all' ? null : Number(selectedPage)
    setLoadState({ status: 'loading' })
    void getDocumentText(docId, { page: pageNum, offset: 0, limit: DEFAULT_TEXT_LIMIT, signal: controller.signal }).then(
      (range) => {
        if (controller.signal.aborted || generationRef.current !== requestGen) return
        setLoadState({
          status: 'ready',
          range,
          accumulated: range.text ?? '',
          loadingMore: false,
          moreError: null,
        })
      },
      (error: unknown) => {
        if (controller.signal.aborted || generationRef.current !== requestGen) return
        const message = error instanceof DocumentsApiError ? error.message : 'Could not load extracted OCR text.'
        setLoadState({ status: 'error', message })
      },
    )
    return () => {
      generationRef.current += 1
      controller.abort()
      loadMoreAbortRef.current?.abort()
      loadMoreAbortRef.current = null
    }
  }, [docId, version, hasText, selectedPage, reloadKey])

  async function loadMore() {
    if (
      loadState.status !== 'ready' ||
      !loadState.range.has_more ||
      loadState.range.next_offset === null ||
      loadState.loadingMore ||
      loadMoreAbortRef.current !== null
    ) {
      return
    }
    const requestGen = generationRef.current
    const requestDocId = docId
    const pageNum = selectedPage === 'all' ? null : Number(selectedPage)
    const expectedRangeVersion = loadState.range.version
    const expectedOffset = loadState.range.offset
    const nextOffset = loadState.range.next_offset
    const controller = new AbortController()
    loadMoreAbortRef.current = controller

    setLoadState((current) =>
      current.status === 'ready' ? { ...current, loadingMore: true, moreError: null } : current,
    )
    try {
      const nextRange = await getDocumentText(requestDocId, {
        page: pageNum,
        offset: nextOffset,
        limit: DEFAULT_TEXT_LIMIT,
        signal: controller.signal,
      })
      if (controller.signal.aborted || generationRef.current !== requestGen) return
      if (
        nextRange.document_id !== requestDocId ||
        nextRange.version !== expectedRangeVersion ||
        nextRange.page !== pageNum
      ) {
        return
      }
      setLoadState((current) => {
        if (
          current.status !== 'ready' ||
          generationRef.current !== requestGen ||
          current.range.document_id !== requestDocId ||
          current.range.version !== expectedRangeVersion ||
          current.range.page !== pageNum ||
          current.range.offset !== expectedOffset
        ) {
          return current
        }
        return {
          status: 'ready',
          range: nextRange,
          accumulated: `${current.accumulated}${nextRange.text ?? ''}`,
          loadingMore: false,
          moreError: null,
        }
      })
    } catch (error: unknown) {
      if (controller.signal.aborted || generationRef.current !== requestGen) return
      const message = error instanceof DocumentsApiError ? error.message : 'Could not load more OCR text.'
      setLoadState((current) =>
        current.status === 'ready' && generationRef.current === requestGen
          ? { ...current, loadingMore: false, moreError: message }
          : current,
      )
    } finally {
      if (loadMoreAbortRef.current === controller) {
        loadMoreAbortRef.current = null
      }
    }
  }

  return {
    selectedPage,
    setSelectedPage,
    loadState,
    loadMore,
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
