import { Button } from '../../ui'
import { MAX_UPLOAD_SELECTION, type UploadBatchItem } from '../documentsTypes'

const settled = (item: UploadBatchItem) => item.status !== 'queued' && item.status !== 'uploading'
const problem = (item: UploadBatchItem) => item.status === 'failed' || item.status === 'rejected'

// The current upload's progress and anything that needs the operator. An accepted file resolves into the
// list; its row stays (with Open) only while the list does not show it.
export function UploadPanel({
  items,
  droppedCount,
  listedIds,
  onRetry,
  onOpenDocument,
  onDismiss,
}: {
  items: UploadBatchItem[]
  droppedCount: number
  listedIds: ReadonlySet<string>
  onRetry: (clientId: string) => void
  onOpenDocument: (documentId: string) => void
  onDismiss: () => void
}) {
  const rows = items.filter((item) => item.status !== 'processing' || !item.documentId || !listedIds.has(item.documentId))
  if (rows.length === 0 && droppedCount === 0) return null
  const idle = items.every(settled)

  return (
    <section className="documents-uploads border-b border-line-soft px-gutter py-2" aria-label="Uploads" aria-live="polite">
      {droppedCount > 0 && (
        <p className="m-0 mb-1.5 font-mono text-xs text-danger" role="alert">
          {droppedCount} {droppedCount === 1 ? 'file was' : 'files were'} not added: at most {MAX_UPLOAD_SELECTION} per
          upload.
        </p>
      )}
      {rows.length > 0 && (
        // Bounded, with its own scroll, so a full batch leaves search and the list in view.
        <ul className="m-0 flex max-h-[min(25dvh,10rem)] list-none flex-col overflow-y-auto overscroll-contain p-0">
          {rows.map((item) => (
            <li
              key={item.clientId}
              className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1 py-1 font-mono text-xs"
            >
              <div className="flex min-w-0 flex-1 flex-wrap items-baseline gap-x-2 gap-y-0.5">
                <span className="min-w-0 wrap-anywhere text-fg">{item.label}</span>
                {problem(item) ? (
                  <span className="min-w-0 wrap-anywhere text-2xs text-danger" role="alert">
                    {item.message ?? 'Upload failed.'}
                  </span>
                ) : (
                  <span className="text-2xs text-muted">
                    {item.status === 'processing' ? 'added' : item.status === 'uploading' ? 'uploading…' : 'waiting'}
                  </span>
                )}
              </div>
              <div className="flex shrink-0 items-center gap-1.5">
                {item.status === 'processing' && item.documentId && (
                  <Button aria-label={`Open ${item.label}`} onClick={() => onOpenDocument(item.documentId!)}>
                    Open
                  </Button>
                )}
                {item.status === 'failed' && item.mime !== null && (
                  <Button aria-label={`Retry ${item.label}`} onClick={() => onRetry(item.clientId)}>
                    Retry
                  </Button>
                )}
              </div>
            </li>
          ))}
        </ul>
      )}
      {idle && (
        <Button className="ghost" aria-label="Clear uploads" onClick={onDismiss}>
          Clear
        </Button>
      )}
    </section>
  )
}
