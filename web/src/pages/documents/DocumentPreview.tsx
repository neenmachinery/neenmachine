import { useEffect, useState } from 'react'
import { Button } from '../../ui'
import { DocumentsApiError, fetchDocumentRawBlob, isNotReadyError } from '../documentsApi'

type PreviewState =
  | { status: 'hidden' }
  | { status: 'loading' }
  | { status: 'ready'; url: string; mime: string }
  | { status: 'error'; message: string }

// The decrypted original, held only as an object URL while it is shown.
export function DocumentPreview({
  docId,
  mime,
  title,
  visible,
  onVaultNotReady,
}: {
  docId: string
  mime: string
  title: string
  visible: boolean
  onVaultNotReady?: (error: DocumentsApiError) => void
}) {
  const [reloadKey, setReloadKey] = useState(0)
  const [imageDecodeFailed, setImageDecodeFailed] = useState(false)
  const [state, setState] = useState<PreviewState>({ status: 'hidden' })

  useEffect(() => {
    setImageDecodeFailed(false)
    if (!visible) {
      setState({ status: 'hidden' })
      return
    }
    const controller = new AbortController()
    let objectUrl: string | null = null
    setState({ status: 'loading' })

    void fetchDocumentRawBlob(docId, controller.signal).then(
      ({ blob, mime: serverMime }) => {
        if (controller.signal.aborted) return
        objectUrl = URL.createObjectURL(blob)
        setState({ status: 'ready', url: objectUrl, mime: serverMime })
      },
      (error: unknown) => {
        if (controller.signal.aborted) return
        if (isNotReadyError(error)) onVaultNotReady?.(error)
        const message = error instanceof DocumentsApiError ? error.message : 'Could not load the original.'
        setState({ status: 'error', message })
      },
    )

    return () => {
      controller.abort()
      if (objectUrl) {
        URL.revokeObjectURL(objectUrl)
        objectUrl = null
      }
    }
  }, [docId, visible, reloadKey])

  if (!visible) return null
  const shownMime = state.status === 'ready' ? state.mime : mime
  const isPdf = shownMime === 'application/pdf'

  return (
    <section className="mt-4" aria-label="Original">
      {state.status === 'loading' && (
        <div className="h-[min(40dvh,20rem)] border border-line-soft bg-stripe" role="status" aria-busy="true">
          <span className="sr-only">Loading original</span>
        </div>
      )}

      {state.status === 'error' && (
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5" role="alert">
          <p className="m-0 min-w-0 font-mono text-xs text-danger wrap-anywhere">{state.message}</p>
          <Button onClick={() => setReloadKey((n) => n + 1)}>Retry</Button>
        </div>
      )}

      {state.status === 'ready' && isPdf && (
        <iframe
          className="block h-[min(60dvh,36rem)] w-full max-w-full border border-line-strong bg-stripe"
          src={state.url}
          title={`${title} PDF preview`}
        />
      )}

      {state.status === 'ready' &&
        !isPdf &&
        (imageDecodeFailed ? (
          <p className="m-0 font-mono text-xs text-muted">This browser cannot show this file. Download the original.</p>
        ) : (
          <div className="border border-line-strong bg-stripe p-2">
            <img
              className="mx-auto block max-h-[min(60dvh,36rem)] max-w-full object-contain"
              src={state.url}
              alt={`${title} original preview`}
              onError={() => setImageDecodeFailed(true)}
            />
          </div>
        ))}
    </section>
  )
}
