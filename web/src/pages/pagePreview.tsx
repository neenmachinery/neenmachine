import { useEffect } from 'react'
import { useNavigate, useSearchParams } from 'react-router'
import { notice } from '../notice'
import { actsOnOnePress } from '../onePress'
import { Ago } from '../Time'
import { Button } from '../ui'
import { restoreFailure, useRestore } from './pageHistory'
import { type PageVersion, type PublishedPage } from './pagesApi'
import { useVersions, type ReaderState } from './pagesQuery'

// Preview: `?version=n` shows that earlier version, read-only, with no bridge and no recorded open.
// `asked`: the parameter, whatever it holds. `preview`: the earlier version it names; `shown`: its row, once loaded.
// An unknown or current version shows the current page and drops the parameter; a link to a version that is gone
// (deleted, or past the 20 kept) says so once.
export function usePreview(id: string, page: PublishedPage | undefined, reader: ReaderState | null) {
  const navigate = useNavigate()
  const [search] = useSearchParams()
  const asked = search.has('version') ? Number(search.get('version')) : undefined
  const preview = asked !== undefined && Number.isSafeInteger(asked) && asked >= 1 && asked !== page?.version ? asked : undefined
  const versions = useVersions(id, preview !== undefined)
  const shown = preview === undefined ? undefined : versions.data?.find(row => row.version === preview)
  const drop = asked !== undefined && !!page && (preview === undefined || (versions.isSuccess && (!shown || shown.current)))
  const gone = drop && preview !== undefined && !shown && preview < page.version
  const toCurrent = () => void navigate({ search: '' }, { replace: true, state: reader })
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
  return <div className="page-reader-preview" role="region" aria-label="version preview">
    <p role="status"><strong>viewing version {preview}</strong>
      {shown && <>{shown.title !== page.title && <> · titled “{shown.title}”</>} · <Ago iso={shown.created_at} />{shown.note && <> · <span title={shown.note}>{shown.note}</span></>}</>}
      {failed && <> · could not load this version.</>}</p>
    {failure && <p className="form-error" role="alert">{failure}</p>}
    <Button ref={actsOnOnePress} tabIndex={0} compact className="primary" busy={pending} disabled={!online || !shown}
      onClick={() => restore(page, preview, onLeave)}>restore this version</Button>
    <Button tabIndex={0} compact className="ghost" onClick={onLeave}>back to current</Button>
  </div>
}
