import { type QueryClient, useMutation, useQueryClient } from '@tanstack/react-query'
import { Fragment, useRef, useState } from 'react'
import { Dialog } from '../Dialog'
import { notice } from '../notice'
import { actsOnOnePress } from '../onePress'
import { size } from '../size'
import { Ago } from '../Time'
import { Button } from '../ui'
import { ArtifactRefusal } from './artifactCommands'
import { type PageVersion, type PublishedPage } from './pagesApi'
import { AlreadyDone, historyBusy, pageWrites, usePages, usePageWrite, useVersions } from './pagesQuery'

const sentence = (text: string) => /[.!?]$/.test(text) ? text : `${text}.`

// A refused restore in the reader's words, or nothing when this tab already made it. Every 409 has already refreshed
// the library and the history: in history the list shows it, elsewhere the history is where to look.
export const restoreFailure = (error: Error, inHistory = false) => error instanceof AlreadyDone ? undefined
  : error instanceof ArtifactRefusal && error.status === 409 && error.message === 'the page changed'
    ? `the page changed since you looked. nothing was restored${inHistory ? '.' : '; check its history again.'}` : sentence(error.message)

// Restore `version` as the page's newest version. The notice offers undo: restoring the version that was current, only
// while the page is still at the version this restore made.
export function useRestore() {
  const client = useQueryClient()
  const write = useMutation(pageWrites(client))
  const restore = (page: PublishedPage, version: number, onRestored: (saved: PublishedPage) => void) => {
    if (historyBusy(page.id)) return
    write.mutate({ restore: page, version, ifCurrent: page.version }, {
      onSuccess: saved => {
        if (!saved) return
        offerUndo(client, page.version, version, saved)
        onRestored(saved)
      },
    })
  }
  return { restore, pending: write.isPending, version: write.variables && 'restore' in write.variables ? write.variables.version : undefined, error: write.error, reset: write.reset }
}

function offerUndo(client: QueryClient, before: number, version: number, saved: PublishedPage) {
  // One notice per version made: sonner keeps a dismissed id, so a reused one would not show again.
  const id = `page-restore-${saved.id}-${saved.version}`
  notice.undo(`restored version ${version} as version ${saved.version}.`, { id, duration: 6000, undo: () => {
    // A plain call, not a hook: the undo can outlive the reader. Its result is a new notice: the undo one is leaving.
    pageWrites(client).mutationFn({ restore: saved, version: before, ifCurrent: saved.version }).then(
      back => notice.success(`restored version ${before} as version ${back!.version}.`, { id: `${id}-undo` }),
      (error: Error) => {
        if (error instanceof AlreadyDone) return
        notice.error(error instanceof ArtifactRefusal && error.message === 'the page changed'
          ? 'could not undo: the page changed since. open history from the page actions to see its versions.' : `could not undo. ${restoreFailure(error)}`, { id: `${id}-undo` })
      })
  } })
}

// The page's versions, newest first. An earlier version can be previewed in the reader, restored in one click (undo
// in the notice), or deleted for good. Focus starts on the dialog's title on every open, whether the list is loaded
// or not. Row buttons have tabIndex 0, like the reader's bar: Safari's default Tab skips buttons without one.
export function PageHistory({ page, onClose, onPreview, onRestored }: {
  page: PublishedPage; onClose: () => void; onPreview: (version: number) => void; onRestored: () => void
}) {
  const versions = useVersions(page.id, true)
  const { online } = usePages(false)
  const { restore, pending, version: restoring, error } = useRestore()
  // A restore succeeded: the dialog is closing, and its restore buttons stay busy until it is gone.
  const [restored, setRestored] = useState(false)
  const restoreBusy = pending || restored
  const [deleting, setDeleting] = useState<{ version: number; opener: HTMLElement }>()
  const closeButton = useRef<HTMLElement>(null)
  const failure = error && restoreFailure(error, true)
  return <Dialog open title={`history of ${page.title}`} closeLabel="close"  busy={pending} onOpenChange={onClose} initialFocus="title"
    description="the newest 20 versions are kept. older ones are deleted on the next replace or restore.">
    {(close, complete) => <>
      {failure && <p className="form-error m-0 text-[12px] text-danger empty:hidden" role="alert">{failure}</p>}
      {versions.isPending ? <p role="status">loading versions…</p>
        : versions.isError ? <p role="alert">could not load the versions. <Button tabIndex={0} busy={versions.isFetching} onClick={() => void versions.refetch()}>retry</Button></p>
        : <ol className="my-[12px] list-none p-0 [&_p]:m-0 [&_p]:mb-[2px]">{versions.data.map(row => { const busy = restoring === row.version && restoreBusy; return <li key={row.version} className="border-t border-line-soft py-[10px] last:border-b">
          <Version row={row} title={page.title} />
          {!row.current && <div className="actions flex flex-wrap items-center gap-1.5 mt-[8px]">
            <Button tabIndex={0} onClick={() => complete(() => onPreview(row.version))}>preview</Button>
            {/* Keep both label widths reserved while the active label changes. */}
            <Button ref={actsOnOnePress} tabIndex={0} className="[&>span[hidden]]:inline [&>span[hidden]]:invisible" busy={busy} failed={!!failure && restoring === row.version} disabled={!online || (restoreBusy && restoring !== row.version)}
              onClick={() => restore(page, row.version, () => { setRestored(true); complete(onRestored) })}>
              <span hidden={busy}>restore</span><span hidden={!busy}>restoring…</span></Button>
            <Button tabIndex={0} className="ghost danger" disabled={!online || restoreBusy} aria-label={`delete version ${row.version}…`}
              onClick={event => setDeleting({ version: row.version, opener: event.currentTarget })}>delete…</Button>
          </div>}
        </li> })}</ol>}
      <div className="actions flex flex-wrap items-center gap-1.5 justify-end" ref={node => { closeButton.current = node?.querySelector('button') ?? null }}>{close}</div>
      {deleting && <DeleteVersion page={page} version={deleting.version} onClose={() => setDeleting(undefined)}
        finalFocus={deleted => deleted ? closeButton.current ?? false : deleting.opener} />}
    </>}
  </Dialog>
}

// The meta line's parts: each one's separator stays at its end, so a wrapped line never starts with one.
function Version({ row, title }: { row: PageVersion; title: string }) {
  const parts = [row.published_by && <>by {row.published_by}</>, <Ago iso={row.created_at} />, size(row.size),
    `${row.file_count}\u00a0${row.file_count === 1 ? 'file' : 'files'}`, row.restored_from !== null && `restored from version ${row.restored_from}`].filter(Boolean)
  return <>
    <p className="flex items-center gap-[8px]"><strong>version {row.version}</strong>{row.current && <span className="rounded-control border border-line-strong px-[6px] font-mono text-[11px]/[18px] text-muted">current</span>}</p>
    {/* A restore takes the version's title with it: say so when it is not the page's title now. */}
    {row.title !== title && <p className="wrap-anywhere">titled “{row.title}”</p>}
    <p className={row.note ? undefined : 'muted'}>{row.note ?? 'no note'}</p>
    <p className="font-mono text-[12px]/[18px] text-muted tabular-nums">{parts.map((part, at) => <Fragment key={at}>{part}{at < parts.length - 1 && <>&nbsp;· </>}</Fragment>)}</p>
  </>
}

// Deleting a version is permanent: it is how a leaked secret leaves the page's history. One deleted meanwhile (another
// tab) is gone all the same: the dialog closes and says so.
function DeleteVersion({ page, version, onClose, finalFocus }: {
  page: PublishedPage; version: number; onClose: () => void; finalFocus: (deleted: boolean) => HTMLElement | false
}) {
  const { online } = usePages(false)
  const remove = usePageWrite()
  const deleted = useRef(false)
  const done = (complete: (afterClose?: () => void) => void, message: string) => {
    deleted.current = true
    complete(() => notice.success(message))
  }
  // Deleted meanwhile (404), or this tab deleted it already (AlreadyDone): no error to show. A dialog that is closing
  // after its own delete says nothing more; one opened on a row the list still shows closes and says so.
  const isGone = (error: Error | null) => error instanceof AlreadyDone || (error instanceof ArtifactRefusal && error.status === 404)
  const gone = isGone(remove.error)
  return <Dialog open title={`delete version ${version}?`} intent="danger" busy={remove.isPending} onOpenChange={onClose}
    finalFocus={() => finalFocus(deleted.current)}
    description={`version ${version} of ${page.title} is deleted permanently, with its files unless another version uses them. it cannot be brought back.`}>
    {(cancel, complete) => <form onSubmit={event => {
      event.preventDefault()
      if (historyBusy(page.id)) return
      remove.mutate({ deleteVersion: { id: page.id, version } }, {
        onSuccess: () => done(complete, `deleted version ${version}.`),
        onError: error => { if (isGone(error) && !deleted.current) done(complete, `version ${version} was already deleted.`) },
      })
    }}>
      {remove.error && !gone && <p className="form-error m-0 text-[12px] text-danger empty:hidden" role="alert">{sentence(remove.error.message)}</p>}
      <div className="actions flex flex-wrap items-center gap-1.5">{cancel}<Button tabIndex={0} type="submit" className="danger" busy={remove.isPending} failed={remove.isError} disabled={!online}>
        {remove.isPending ? 'deleting…' : 'delete version'}</Button></div>
    </form>}
  </Dialog>
}
