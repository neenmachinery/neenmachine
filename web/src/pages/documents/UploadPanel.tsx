import { size } from '../../size'
import { Button, Note, StatusBadge } from '../../ui'
import { MAX_UPLOAD_SELECTION, type UploadBatchItem } from '../documentsTypes'

function uploadTone(status: UploadBatchItem['status']): 'neutral' | 'good' | 'warn' | 'bad' {
  switch (status) {
    case 'processing': return 'good'
    case 'failed':
    case 'rejected': return 'bad'
    case 'queued':
    case 'uploading': return 'neutral'
  }
}

function uploadStatusLabel(status: UploadBatchItem['status']): string {
  switch (status) {
    case 'queued': return 'queued'
    case 'uploading': return 'uploading…'
    case 'processing': return 'processing locally'
    case 'failed': return 'failed'
    case 'rejected': return 'not accepted'
  }
}

export function UploadPanel({
  items,
  droppedCount,
  onRetry,
  onOpenDocument,
  onDismiss,
}: {
  items: UploadBatchItem[]
  droppedCount: number
  onRetry: (clientId: string) => void
  onOpenDocument: (documentId: string) => void
  onDismiss: () => void
}) {
  if (items.length === 0 && droppedCount === 0) return null
  const activeCount = items.filter((item) => item.status === 'queued' || item.status === 'uploading').length
  const failedCount = items.filter((item) => item.status === 'failed' || item.status === 'rejected').length
  const acceptedCount = items.filter((item) => item.status === 'processing').length

  return (
    <section
      className="documents-uploads border-b border-line-soft bg-stripe px-gutter py-3"
      aria-label="Upload status"
      aria-live="polite"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="m-0 font-mono text-xs text-fg">
          <strong>Uploads</strong>
          {' · '}
          <span className="text-muted tabular-nums">
            {items.length} {items.length === 1 ? 'file' : 'files'}
            {acceptedCount > 0 ? ` · ${acceptedCount} processing` : ''}
            {failedCount > 0 ? ` · ${failedCount} failed` : ''}
            {activeCount > 0 ? ` · ${activeCount} in flight` : ''}
          </span>
        </p>
        {activeCount === 0 && (
          <Button className="ghost" onClick={onDismiss}>
            Clear upload list
          </Button>
        )}
      </div>

      {droppedCount > 0 && (
        <Note tone="warn" role="alert" className="my-2!">
          <p className="m-0 text-xs">
            At most {MAX_UPLOAD_SELECTION} files can be uploaded per selection. {droppedCount}{' '}
            {droppedCount === 1 ? 'extra file was' : 'extra files were'} not queued.
          </p>
        </Note>
      )}

      {items.length > 0 && (
        <ul className="m-0 mt-2 flex list-none flex-col gap-1.5 p-0">
          {items.map((item) => (
            <li
              key={item.clientId}
              className="flex flex-wrap items-center justify-between gap-2 border border-line-strong bg-canvas px-2.5 py-2 font-mono text-xs"
            >
              <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                <div className="flex min-w-0 flex-wrap items-center gap-2">
                  <span className="min-w-0 wrap-anywhere text-fg">{item.label}</span>
                  <span className="shrink-0 text-2xs text-muted tabular-nums">{size(item.sizeBytes)}</span>
                  <StatusBadge tone={uploadTone(item.status)}>{uploadStatusLabel(item.status)}</StatusBadge>
                </div>
                {item.message && (
                  <p
                    className={`m-0 text-2xs wrap-anywhere ${
                      item.status === 'failed' || item.status === 'rejected' ? 'text-danger' : 'text-muted'
                    }`}
                    role={item.status === 'failed' || item.status === 'rejected' ? 'alert' : undefined}
                  >
                    {item.message}
                  </p>
                )}
              </div>
              <div className="flex shrink-0 flex-wrap items-center gap-1.5">
                {item.documentId && (
                  <Button onClick={() => onOpenDocument(item.documentId!)}>
                    Open
                  </Button>
                )}
                {item.status === 'failed' && item.mime !== null && (
                  <Button onClick={() => onRetry(item.clientId)}>
                    Retry
                  </Button>
                )}
              </div>
            </li>
          ))}
        </ul>
      )}
    </section>
  )
}
