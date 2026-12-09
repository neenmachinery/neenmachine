import { type QueryClient, useMutation, useQueryClient } from '@tanstack/react-query'
import { useRef, useState } from 'react'
import { Dialog } from '../Dialog'
import { notice } from '../notice'
import { size } from '../size'
import { Ago } from '../Time'
import { Button } from '../ui'
import { ArtifactRefusal } from './artifactCommands'
import { type PageVersion, type PublishedPage } from './pagesApi'
import { pageWrites, usePages, useVersionDelete, useVersions } from './pagesQuery'

const sentence = (text: string) => /[.!?]$/.test(text) ? text : `${text}.`

// A refused restore in the reader's words. Every 409 has already refreshed the library and the history.
export const restoreFailure = (error: Error) => error instanceof ArtifactRefusal && error.status === 409 && error.message === 'the page changed'
  ? 'the page changed since you looked. nothing was restored; check its history again.' : sentence(error.message)

// Restore `version` as the page's newest version. The notice offers undo: restoring the version that was current, only
// while the page is still at the version this restore made.
export function useRestore() {
  const client = useQueryClient()
  const write = useMutation(pageWrites(client))
  const restore = (page: PublishedPage, version: number, onRestored: (saved: PublishedPage) => void) =>
    write.mutate({ restore: page, version, ifCurrent: page.version }, {
      onSuccess: saved => {
        if (!saved) return
        offerUndo(client, page.version, version, saved)
        onRestored(saved)
      },
    })
  return { restore, pending: write.isPending, version: write.variables && 'restore' in write.variables ? write.variables.version : undefined, error: write.error, reset: write.reset }
}

function offerUndo(client: QueryClient, before: number, version: number, saved: PublishedPage) {
  // One notice per version made: sonner keeps a dismissed id, so a reused one would not show again.
  const id = `page-restore-${saved.id}-${saved.version}`
  notice.undo(`restored version ${version} as version ${saved.version}.`, { id, duration: 6000, undo: () => {
    // A plain call, not a hook: the undo can outlive the reader. Its result is a new notice: the undo one is leaving.
    pageWrites(client).mutationFn({ restore: saved, version: before, ifCurrent: saved.version }).then(
      back => notice.success(`restored version ${before} as version ${back!.version}.`, { id: `${id}-undo` }),
      (error: Error) => notice.error(error instanceof ArtifactRefusal && error.message === 'the page changed'
        ? 'could not undo: the page changed since. open history from the page actions to see its versions.' : `could not undo. ${restoreFailure(error)}`, { id: `${id}-undo` }))
  } })
}

// The page's versions, newest first. An earlier version can be previewed in the reader, restored in one click (undo
// in the notice), or deleted for good.
export function PageHistory({ page, onClose, onPreview, onRestored }: {
  page: PublishedPage; onClose: () => void; onPreview: (version: number) => void; onRestored: () => void
}) {
  const versions = useVersions(page.id, true)
  const { online } = usePages(false)
  const { restore, pending, version: restoring, error } = useRestore()
  const [deleting, setDeleting] = useState<{ version: number; opener: HTMLElement }>()
  const closeButton = useRef<HTMLElement>(null)
  return <Dialog open title={`history of ${page.title}`} closeLabel="close" className="page-history" busy={pending} onOpenChange={onClose}
    description="the newest 20 versions are kept. older ones are deleted on the next replace or restore.">
    {(close, complete) => <>
      {error && <p className="form-error" role="alert">{restoreFailure(error)}</p>}
      {versions.isPending ? <p role="status">loading versions…</p>
        : versions.isError ? <p role="alert">could not load the versions. <Button busy={versions.isFetching} onClick={() => void versions.refetch()}>retry</Button></p>
        : <ol className="page-history-list">{versions.data.map(row => <li key={row.version}>
          <Version row={row} />
          {!row.current && <div className="actions">
            <Button onClick={() => complete(() => onPreview(row.version))}>preview</Button>
            <Button busy={restoring === row.version && pending} disabled={!online || (pending && restoring !== row.version)}
              onClick={() => restore(page, row.version, () => complete(onRestored))}>restore</Button>
            <Button className="ghost danger" disabled={!online || pending} aria-label={`delete version ${row.version}…`}
              onClick={event => setDeleting({ version: row.version, opener: event.currentTarget })}>delete…</Button>
          </div>}
        </li>)}</ol>}
      <div className="actions page-history-close" ref={node => { closeButton.current = node?.querySelector('button') ?? null }}>{close}</div>
      {deleting && <DeleteVersion page={page} version={deleting.version} onClose={() => setDeleting(undefined)}
        finalFocus={deleted => deleted ? closeButton.current ?? false : deleting.opener} />}
    </>}
  </Dialog>
}

function Version({ row }: { row: PageVersion }) {
  return <>
    <p className="page-history-head"><strong>version {row.version}</strong>{row.current && <span className="page-history-current">current</span>}</p>
    <p className={row.note ? 'page-history-note' : 'page-history-note muted'}>{row.note ?? 'no note'}</p>
    <p className="page-history-meta">
      {row.published_by && <>by {row.published_by} · </>}<Ago iso={row.created_at} /> · {size(row.size)} · {row.file_count}&nbsp;{row.file_count === 1 ? 'file' : 'files'}
      {row.restored_from !== null && <> · restored from version {row.restored_from}</>}
    </p>
  </>
}

// Deleting a version is permanent: it is how a leaked secret leaves the page's history.
function DeleteVersion({ page, version, onClose, finalFocus }: {
  page: PublishedPage; version: number; onClose: () => void; finalFocus: (deleted: boolean) => HTMLElement | false
}) {
  const { online } = usePages(false)
  const remove = useVersionDelete()
  const deleted = useRef(false)
  return <Dialog open title={`delete version ${version}?`} intent="danger" busy={remove.isPending} onOpenChange={onClose}
    finalFocus={() => finalFocus(deleted.current)}
    description={`version ${version} of ${page.title} is deleted permanently, with its files unless another version uses them. it cannot be brought back.`}>
    {(cancel, complete) => <form onSubmit={event => {
      event.preventDefault()
      remove.mutate({ id: page.id, version }, { onSuccess: () => {
        deleted.current = true
        complete(() => notice.success(`deleted version ${version}.`))
      } })
    }}>
      {remove.error && <p className="form-error" role="alert">{sentence(remove.error.message)}</p>}
      <div className="actions">{cancel}<Button type="submit" className="danger" busy={remove.isPending} disabled={!online}>
        {remove.isPending ? 'deleting…' : 'delete version'}</Button></div>
    </form>}
  </Dialog>
}
