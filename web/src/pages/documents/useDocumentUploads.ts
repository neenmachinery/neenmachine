import { useCallback, useEffect, useRef, useState } from 'react'
import { DocumentsApiError, isNotReadyError, uploadDocument } from '../documentsApi'
import { MAX_UPLOAD_SELECTION, type UploadBatchItem, clientUploadHint } from '../documentsTypes'

function makeExternalId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return `web-${crypto.randomUUID()}`
  }
  return `web-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`
}

export function useDocumentUploads({
  onBatchAccepted,
  onVaultNotReady,
}: {
  onBatchAccepted: () => void
  onVaultNotReady: (error: DocumentsApiError) => void
}) {
  const [items, setItems] = useState<UploadBatchItem[]>([])
  const [droppedCount, setDroppedCount] = useState(0)
  const itemsRef = useRef<UploadBatchItem[]>([])
  const runningRef = useRef(false)
  const abortRef = useRef<AbortController | null>(null)
  const mountedRef = useRef(true)

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      abortRef.current?.abort()
      abortRef.current = null
    }
  }, [])

  const updateItems = useCallback((updater: (current: UploadBatchItem[]) => UploadBatchItem[]) => {
    const next = updater(itemsRef.current)
    itemsRef.current = next
    if (mountedRef.current) setItems(next)
  }, [])

  const pump = useCallback(async () => {
    if (runningRef.current) return
    runningRef.current = true
    let anyAccepted = false
    try {
      while (mountedRef.current) {
        const next = itemsRef.current.find((item) => item.status === 'queued')
        if (!next) break
        if (!next.mime) {
          updateItems((current) =>
            current.map((item) =>
              item.clientId === next.clientId
                ? { ...item, status: 'rejected', errorCode: 'unsupported_mime', message: 'Unsupported file type.' }
                : item,
            ),
          )
          continue
        }

        const controller = new AbortController()
        abortRef.current = controller
        updateItems((current) =>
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
          if (controller.signal.aborted || !mountedRef.current) break
          anyAccepted = true
          updateItems((current) =>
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
          if (controller.signal.aborted || !mountedRef.current) break
          if (isNotReadyError(error)) {
            onVaultNotReady(error)
          }
          const code = error instanceof DocumentsApiError ? error.code : 'upload_failed'
          const message =
            error instanceof DocumentsApiError ? error.message : 'Upload failed before the vault confirmed receipt.'
          updateItems((current) =>
            current.map((item) =>
              item.clientId === next.clientId
                ? { ...item, status: 'failed', errorCode: code, message }
                : item,
            ),
          )
        } finally {
          if (abortRef.current === controller) abortRef.current = null
        }
      }
    } finally {
      runningRef.current = false
      if (anyAccepted && mountedRef.current) {
        onBatchAccepted()
      }
    }
  }, [onBatchAccepted, onVaultNotReady, updateItems])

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
      setDroppedCount(overflow)
      updateItems((current) => [...batch, ...current])
      queueMicrotask(() => void pump())
    },
    [pump, updateItems],
  )

  const retryItem = useCallback(
    (clientId: string) => {
      updateItems((current) =>
        current.map((item) =>
          item.clientId === clientId && item.status === 'failed' && item.mime !== null
            ? { ...item, status: 'queued', errorCode: null, message: null }
            : item,
        ),
      )
      queueMicrotask(() => void pump())
    },
    [pump, updateItems],
  )

  const dismiss = useCallback(() => {
    if (runningRef.current) return
    itemsRef.current = []
    setItems([])
    setDroppedCount(0)
  }, [])

  return {
    items,
    droppedCount,
    enqueueFiles,
    retryItem,
    dismiss,
  }
}
