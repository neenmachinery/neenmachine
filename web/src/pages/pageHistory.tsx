import { type QueryClient, useMutation, useQueryClient } from '@tanstack/react-query'
import { useId, useRef, useState } from 'react'
import { Dialog } from '../Dialog'
import { notice } from '../notice'
import { actsOnOnePress } from '../onePress'
import { size } from '../size'
import { Ago } from '../Time'
import { Button, Facts, Note, readingStyle, StatusBadge } from '../ui'
import { ArtifactRefusal } from './artifactCommands'
import { type PageVersion, type PublishedPage } from './pagesApi'
import { AlreadyDone, historyBusy, pageWrites, usePages, usePageWrite, useVersions } from './pagesQuery'

const sentence = (text: string) => /[.!?]$/.test(text) ? text : `${text}.`

// A refused restore in the reader's words, or nothing when this tab already made it. Every 409 has already refreshed
// the library and the history: in history the list shows it, elsewhere the history is where to look.
export const restoreFailure = (error: Error, inHistory = false) => error instanceof AlreadyDone ? undefined
  : error instanceof ArtifactRefusal && error.status === 409 && error.message === 'the page changed'
    ? `the page changed since you looked. nothing was restored${inHistory ? '.' : '; check its history again.'}` : sentence(error.message)

// The server keeps each page's newest 20 versions: at that cap, a restore (a new version) deletes the oldest one.
// The rule, said only when it applies, beside each way to restore: history and the version preview.
const keptVersions = 20
export const restorePrunes = (rows: PageVersion[] | undefined) => rows && rows.length >= keptVersions
  ? `the newest ${keptVersions} versions are kept: restoring deletes version ${Math.min(...rows.map(row => row.version))}.` : undefined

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
  const prunes = restorePrunes(versions.data)
  const prunesId = useId()
  return <Dialog open title={`history of ${page.title}`} closeLabel="close"  busy={pending} onOpenChange={onClose} initialFocus="title">
    {(close, complete) => <>
      {failure && <Note tone="danger" role="alert" label="restore failed">{failure}</Note>}
      {versions.isPending ? <p role="status">loading versions…</p>
        : versions.isError ? <Note tone="danger" role="alert" label="could not load the versions"><Button tabIndex={0} busy={versions.isFetching} onClick={() => void versions.refetch()}>retry</Button></Note>
        : <>{prunes && <p id={prunesId} className="mt-3 mb-0 text-xs text-muted">{prunes}</p>}<ol className="my-3 ms-1 list-none border-s border-line-strong p-0">{versions.data.map(row => { const busy = restoring === row.version && restoreBusy; return <li key={row.version} className="relative min-w-0 ps-4 pb-4 last:pb-0 before:absolute before:-start-1 before:top-2 before:size-[7px] before:bg-fg">
          <Version row={row} title={page.title} />
          {!row.current && <div className="actions flex flex-wrap items-center gap-1.5 mt-[8px]">
            <Button tabIndex={0} onClick={() => complete(() => onPreview(row.version))}>preview</Button>
            {/* Stack rest and busy labels in one grid cell so the button keeps one width and siblings never shift. */}
            <Button ref={actsOnOnePress} tabIndex={0}
              className="aria-busy:opacity-100! aria-busy:cursor-progress! aria-busy:bg-selected aria-busy:border-fg forced-colors:aria-busy:text-[ButtonText]!"
              busy={busy} aria-busy={busy || undefined} aria-describedby={prunes && prunesId} failed={!!failure && restoring === row.version}
              disabled={!online || (restoreBusy && restoring !== row.version)}
              onClick={() => restore(page, row.version, () => { setRestored(true); complete(onRestored) })}>
              <span className="inline-grid place-items-center [&>*]:[grid-area:1/1]">
                <span aria-hidden={busy || undefined} className={busy ? 'invisible' : undefined}>restore</span>
                <span aria-hidden={!busy || undefined} className={`inline-flex items-center justify-center gap-[6px]${busy ? '' : ' invisible'}`}>
                  <span aria-hidden="true"
                    className={`box-border size-[12px] flex-none rounded-[50%] border-[1.5px] border-fg/25 border-t-fg forced-colors:border-transparent forced-colors:border-t-[ButtonText] forced-colors:border-r-[ButtonText]${busy ? ' motion-safe:animate-spin motion-safe:[animation-duration:750ms] motion-reduce:border-r-fg' : ''}`} />
                  <span>restoring…</span>
                </span>
              </span>
            </Button>
            <Button tabIndex={0} className="ghost danger" disabled={!online || restoreBusy} aria-label={`delete version ${row.version}…`}
              onClick={event => setDeleting({ version: row.version, opener: event.currentTarget })}>delete…</Button>
          </div>}
        </li> })}</ol></>}
      <div className="actions flex flex-wrap items-center gap-1.5 justify-end" ref={node => { closeButton.current = node?.querySelector('button') ?? null }}>{close}</div>
      {deleting && <DeleteVersion page={page} version={deleting.version} onClose={() => setDeleting(undefined)}
        finalFocus={deleted => deleted ? closeButton.current ?? false : deleting.opener} />}
    </>}
  </Dialog>
}

function Version({ row, title }: { row: PageVersion; title: string }) {
  return <>
    <p className="m-0 flex flex-wrap items-center gap-2"><strong>version {row.version}</strong>{row.current && <StatusBadge tone="good">current</StatusBadge>}</p>
    {/* A restore takes the version's title with it: say so when it is not the page's title now. */}
    {row.title !== title && <p className={`${readingStyle} my-1`}>titled “{row.title}”</p>}
    <p className={`${readingStyle} my-1 whitespace-pre-wrap ${row.note ? '' : 'text-muted'}`}>{row.note ?? 'no note'}</p>
    <Facts className="my-2 grid-cols-[repeat(auto-fit,minmax(min(100%,8rem),1fr))] tabular-nums" rows={[
      ['published', <Ago iso={row.created_at} />], ['by', row.published_by],
      ['files', `${row.file_count} · ${size(row.size)}`], ['restored from', row.restored_from === null ? null : `version ${row.restored_from}`],
    ]} />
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
      {remove.error && !gone && <p className="form-error m-0 text-(length:--text-2xs) text-danger empty:hidden" role="alert">{sentence(remove.error.message)}</p>}
      <div className="actions flex flex-wrap items-center gap-1.5">{cancel}<Button tabIndex={0} type="submit" className="danger" busy={remove.isPending} failed={remove.isError} disabled={!online}>
        {remove.isPending ? 'deleting…' : 'delete version'}</Button></div>
    </form>}
  </Dialog>
}
