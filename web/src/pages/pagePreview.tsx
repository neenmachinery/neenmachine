import { useEffect } from 'react'
import { notice } from '../notice'
import { actsOnOnePress } from '../onePress'
import { Ago } from '../Time'
import { Button } from '../ui'
import { setUrlParams, useUrlParams } from '../urlParams'
import { restoreFailure, useRestore } from './pageHistory'
import { type PageVersion, type PublishedPage } from './pagesApi'
import { useVersions } from './pagesQuery'

// Preview: `?version=n` shows that earlier version, read-only, with no bridge and no recorded open.
// `asked`: the parameter, whatever it holds. `preview`: the earlier version it names; `shown`: its row, once loaded.
// An unknown or current version shows the current page and drops the parameter; a link to a version that is gone
// (deleted, or past the 20 kept) says so once.
export function usePreview(id: string, page: PublishedPage | undefined) {
  const search = useUrlParams()
  const asked = search.has('version') ? Number(search.get('version')) : undefined
  const preview = asked !== undefined && Number.isSafeInteger(asked) && asked >= 1 && asked !== page?.version ? asked : undefined
  const versions = useVersions(id, preview !== undefined)
  const shown = preview === undefined ? undefined : versions.data?.find(row => row.version === preview)
  const drop = asked !== undefined && !!page && (preview === undefined || (versions.isSuccess && (!shown || shown.current)))
  const gone = drop && preview !== undefined && !shown && preview < page.version
  // A replace keeps the entry's reader state: a preview never adds a history entry.
  const toCurrent = () => void setUrlParams({ version: null })
  useEffect(() => {
    if (!drop) return
    if (gone) notice.error(`version ${preview} no longer exists; showing the current version.`, { id: `page-version-gone-${id}-${preview}` })
    toCurrent()
  })
  return { asked, preview, shown, failed: versions.isError, toCurrent }
}

// The strip over a previewed version: which one shows, and the way to restore it or go back to the current one.
// Its buttons have tabIndex 0, like the reader's bar: Safari's default Tab skips buttons without one.
export function PreviewStrip({ page, preview, shown, failed, online, onLeave }: {
  page: PublishedPage; preview: number; shown?: PageVersion; failed: boolean; online: boolean; onLeave: () => void
}) {
  const { restore, pending, error } = useRestore()
  const failure = error && restoreFailure(error)
  return <div className="box-border flex min-h-[40px] flex-none flex-wrap items-center gap-x-[6px] gap-y-[4px] border-b border-line-soft bg-canvas px-[8px] py-[4px] [@media(max-width:700px)]:pl-[max(8px,env(safe-area-inset-left))] [@media(max-width:700px)]:pr-[max(8px,env(safe-area-inset-right))]" role="region" aria-label="version preview">
    <p role="status" className="m-0 min-w-[12rem] flex-1 wrap-anywhere font-mono text-[13px]/[18px] text-muted [&_strong]:font-medium [&_strong]:text-fg [@media(max-width:700px)]:basis-full"><strong>viewing version {preview}</strong>
      {shown && <>{shown.title !== page.title && <> · titled “{shown.title}”</>} · <Ago iso={shown.created_at} />{shown.note && <> · <span title={shown.note}>{shown.note}</span></>}</>}
      {failed && <> · could not load this version.</>}</p>
    {failure && <p className="form-error m-0 text-[12px] text-danger empty:hidden min-w-[12rem] flex-1 basis-full overflow-hidden font-mono text-[13px]/[18px]" role="alert">{failure}</p>}
    <Button ref={actsOnOnePress} tabIndex={0} compact className="primary" busy={pending} failed={!!failure} disabled={!online || !shown}
      onClick={() => restore(page, preview, onLeave)}>restore this version</Button>
    <Button tabIndex={0} compact className="ghost" onClick={onLeave}>back to current</Button>
  </div>
}
