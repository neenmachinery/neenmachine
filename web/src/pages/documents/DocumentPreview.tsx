import { useEffect, useState } from 'react'
import { Button, Note, buttonStyle } from '../../ui'
import { DocumentsApiError, documentRawUrl, fetchDocumentRawBlob } from '../documentsApi'
import { mimeLabel } from '../documentsTypes'

type PreviewState =
  | { status: 'hidden' }
  | { status: 'loading' }
  | { status: 'ready'; url: string; mime: string }
  | { status: 'error'; message: string; code: string | null }

export function DocumentPreview({
  docId,
  mime,
  title,
  onVaultNotReady,
}: {
  docId: string
  mime: string
  title: string
  onVaultNotReady?: (error: DocumentsApiError) => void
}) {
  const [visible, setVisible] = useState(true)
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
        if (
          error instanceof DocumentsApiError &&
          (error.code === 'setup_required' || error.code === 'key_unavailable' || error.code === 'vault_corrupted')
        ) {
          onVaultNotReady?.(error)
        }
        const message =
          error instanceof DocumentsApiError
            ? error.message
            : 'Could not load original preview. Download the original to view it.'
        const code = error instanceof DocumentsApiError ? error.code : null
        setState({ status: 'error', message, code })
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

  const rawHref = documentRawUrl(docId)
  const isPdf = (state.status === 'ready' ? state.mime : mime) === 'application/pdf'
  const isHeic = /^image\/hei[cf]$/i.test(state.status === 'ready' ? state.mime : mime)

  return (
    <section className="mt-6" aria-labelledby={`preview-heading-${docId}`}>
      <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
        <h3 id={`preview-heading-${docId}`} className="m-0 font-mono text-sm font-medium text-fg">
          Original ({mimeLabel(mime)})
        </h3>
        <div className="flex flex-wrap items-center gap-2">
          <Button
            className="ghost"
            aria-pressed={visible}
            onClick={() => setVisible((current) => !current)}
          >
            {visible ? 'Hide preview' : 'Show preview'}
          </Button>
          <a
            data-primitive=""
            data-ui="button"
            className={`${buttonStyle} button min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse`}
            href={rawHref}
            download
          >
            Download original
          </a>
        </div>
      </div>

      {!visible && (
        <p className="m-0 font-mono text-xs text-muted">
          Preview hidden. The temporary browser object URL has been revoked.
        </p>
      )}

      {visible && state.status === 'loading' && (
        <p className="m-0 border border-line-strong bg-stripe px-3 py-4 font-mono text-xs text-muted" role="status">
          Decrypting preview…
        </p>
      )}

      {visible && state.status === 'error' && (
        <Note tone="danger" role="alert" className="my-2!">
          <p className="m-0 text-xs">{state.message}</p>
          <div className="mt-2">
            <Button onClick={() => setReloadKey((n) => n + 1)}>
              Retry preview
            </Button>
          </div>
        </Note>
      )}

      {visible && state.status === 'ready' && isPdf && (
        <div className="flex flex-col gap-2">
          <iframe
            className="block h-[min(60dvh,36rem)] w-full max-w-full border border-line-strong bg-stripe"
            src={state.url}
            title={`${title} PDF preview`}
          />
          <p className="m-0 font-mono text-2xs text-muted">
            Decrypted in memory for this view only (no-store). If the embedded PDF viewer is blank, use Download original.
          </p>
        </div>
      )}

      {visible && state.status === 'ready' && !isPdf && (
        imageDecodeFailed ? (
          <Note className="my-2!">
            <p className="m-0 text-xs">
              {isHeic
                ? 'This browser cannot decode HEIC images inline. Use Download original to view it locally.'
                : 'This browser could not render the image inline. Use Download original to view it locally.'}
            </p>
          </Note>
        ) : (
          <div className="border border-line-strong bg-stripe p-2">
            <img
              className="mx-auto block max-h-[min(60dvh,36rem)] max-w-full object-contain"
              src={state.url}
              alt={`${title} original preview`}
              onError={() => setImageDecodeFailed(true)}
            />
          </div>
        )
      )}
    </section>
  )
}
