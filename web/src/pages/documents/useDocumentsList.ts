import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { DocumentsApiError, isNotReadyError, listDocuments } from '../documentsApi'
import {
  DEFAULT_LIST_LIMIT,
  type DocumentListItem,
  type DocumentListPage,
  type DocumentUrlFilters,
} from '../documentsTypes'

export function useDocumentsList({
  filters,
  enabled,
  onVaultNotReady,
}: {
  filters: DocumentUrlFilters
  enabled: boolean
  onVaultNotReady: (error: DocumentsApiError) => void
}) {
  const queryClient = useQueryClient()
  const filterKey = useMemo(() => JSON.stringify(filters), [filters])
  const currentFilterKeyRef = useRef(filterKey)
  currentFilterKeyRef.current = filterKey
  const generationRef = useRef(0)
  const loadMoreAbortRef = useRef<AbortController | null>(null)

  const [extraPages, setExtraPages] = useState<DocumentListPage[]>([])
  const [moreStatus, setMoreStatus] = useState<string>('idle')

  const listQuery = useQuery({
    queryKey: ['documents', 'list', filters],
    queryFn: ({ signal }) => listDocuments(filters, { limit: DEFAULT_LIST_LIMIT, signal }),
    enabled,
    gcTime: 0,
    retry: false,
    refetchInterval: (query) =>
      query.state.data?.items.some((item) => item.state === 'processing') ? 3000 : false,
  })

  // Surface mid-session readiness loss from list queries.
  useEffect(() => {
    if (listQuery.error && isNotReadyError(listQuery.error)) {
      onVaultNotReady(listQuery.error)
    }
  }, [listQuery.error, onVaultNotReady])

  // Cancel any in-flight load-more and reset extra pages whenever filters, readiness, or mount state change.
  useEffect(() => {
    generationRef.current += 1
    loadMoreAbortRef.current?.abort()
    loadMoreAbortRef.current = null
    setExtraPages([])
    setMoreStatus('idle')
    return () => {
      generationRef.current += 1
      loadMoreAbortRef.current?.abort()
      loadMoreAbortRef.current = null
    }
  }, [filterKey, enabled])

  const firstPage = listQuery.data ?? null

  const { items, lastPage } = useMemo(() => {
    const allPages = firstPage ? [firstPage, ...extraPages] : []
    const deduped: DocumentListItem[] = []
    const seenIds = new Set<string>()
    for (const page of allPages) {
      for (const item of page.items) {
        if (!seenIds.has(item.id)) {
          seenIds.add(item.id)
          deduped.push(item)
        }
      }
    }
    return {
      items: deduped,
      lastPage: allPages.at(-1) ?? null,
    }
  }, [firstPage, extraPages])

  const nextCursor = lastPage?.next_cursor ?? null
  const hasMore = Boolean(lastPage?.has_more && nextCursor)
  const candidatesTruncated = Boolean(firstPage?.candidates_truncated)

  const refreshList = useCallback(() => {
    generationRef.current += 1
    loadMoreAbortRef.current?.abort()
    loadMoreAbortRef.current = null
    setExtraPages([])
    setMoreStatus('idle')
    void queryClient.invalidateQueries({ queryKey: ['documents', 'list'] })
  }, [queryClient])

  const loadMore = useCallback(async () => {
    if (!enabled || !nextCursor || loadMoreAbortRef.current !== null) return
    const requestGen = generationRef.current
    const requestFilterKey = currentFilterKeyRef.current
    const controller = new AbortController()
    loadMoreAbortRef.current = controller
    setMoreStatus('loading')
    try {
      const next = await listDocuments(filters, {
        cursor: nextCursor,
        limit: DEFAULT_LIST_LIMIT,
        signal: controller.signal,
      })
      if (
        controller.signal.aborted ||
        generationRef.current !== requestGen ||
        currentFilterKeyRef.current !== requestFilterKey
      ) {
        return
      }
      setExtraPages((current) => [...current, next])
      setMoreStatus('idle')
    } catch (error) {
      if (
        controller.signal.aborted ||
        generationRef.current !== requestGen ||
        currentFilterKeyRef.current !== requestFilterKey
      ) {
        return
      }
      if (isNotReadyError(error)) {
        onVaultNotReady(error)
        setMoreStatus('idle')
        return
      }
      setMoreStatus(error instanceof DocumentsApiError ? error.message : 'Could not load more documents.')
    } finally {
      if (loadMoreAbortRef.current === controller) {
        loadMoreAbortRef.current = null
      }
    }
  }, [enabled, filters, nextCursor, onVaultNotReady])

  return {
    items,
    hasMore,
    moreStatus,
    candidatesTruncated,
    hasExtraPages: extraPages.length > 0,
    isLoading: listQuery.isLoading,
    isFetching: listQuery.isFetching,
    isError: listQuery.isError,
    error: listQuery.error,
    refetch: listQuery.refetch,
    refreshList,
    loadMore,
  }
}
