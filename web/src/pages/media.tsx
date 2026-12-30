import { useQuery, useQueryClient } from '@tanstack/react-query'
import { type DragEvent, useCallback, useEffect, useId, useRef, useState } from 'react'
import { UnknownWrite } from '../api'
import { Dialog } from '../Dialog'
import { Ago, Until } from '../Time'
import { Button, Glyph, IconButton, Menu, Note, PageHeader, StatusBadge } from '../ui'
import { setUrlParams, useUrlParams } from '../urlParams'
import {
  fetchCandidateDetail,
  drivePaused,
  fetchMediaStatus,
  formatBinaryBytes,
  LIBRARY_PAGE,
  libraryWindowQuery,
  isSafeExternalHttpUrl,
  issueLabel,
  type LibraryRow,
  type LibraryWindow,
  MediaApiError,
  mediaErrorMessage,
  mediaProblems,
  outboxErrorLabel,
  outboxKindLabel,
  readUpload,
  removeCandidate,
} from './mediaApi'
import { type CandidateDraft, MediaItemPane } from './mediaItem'
import { type UploadItem, useUploadQueue } from './mediaUpload'

const ACTIVE_POLL_MS = 5_000
const IDLE_POLL_MS = 60_000

type SectionKey = 'review' | 'library'

function percent(item: UploadItem): number {
  return item.size > 0 ? Math.floor((item.committed / item.size) * 100) : 100
}

function uploadStatus(item: UploadItem): string {
  if (item.error) return item.error
  if (item.phase === 'added') return 'Already added; not canceled'
  if (item.phase === 'canceling') return 'Canceling…'
  if (item.phase === 'finishing') return 'Finishing…'
  if (item.phase === 'waiting') return 'Waiting…'
  return `${percent(item)}%`
}

function UploadRow({ item, onCancel, onRetry, onDismiss }: { item: UploadItem; onCancel: () => void; onRetry: () => void; onDismiss: () => void }) {
  const shaded = Math.min(item.size, item.committed + item.inflight)
  const canceling = item.phase === 'canceling'
  const ended = item.phase === 'added' || item.phase === 'unknown'
  return (
    <li className="flex min-w-0 flex-col gap-1.5 border-b border-line-soft px-3 py-2.5 font-mono text-sm">
      {/* Name, status, and actions wrap as units: a long error never pushes an action off screen. */}
      <div className="flex min-w-0 flex-wrap items-center justify-between gap-x-3 gap-y-1">
        <span className="min-w-0 flex-[1_1_12rem] wrap-anywhere text-fg">{item.name}</span>
        <span className="flex min-w-0 max-w-full flex-wrap items-center justify-end gap-x-2 gap-y-1">
          <span className={`min-w-0 wrap-anywhere text-xs tabular-nums ${item.error ? 'text-danger' : 'text-muted'}`} role={item.error ? 'alert' : undefined}>
            {uploadStatus(item)}
          </span>
          {ended && (
            <Button className="ghost shrink-0 max-[700px]:min-h-target-coarse" onClick={onDismiss}>Dismiss</Button>
          )}
          {!canceling && !ended && (
            <span className="flex shrink-0 items-center gap-2">
              {(item.phase === 'failed' || item.phase === 'blocked') && !item.settling && <Button className="max-[700px]:min-h-target-coarse" onClick={onRetry}>Retry</Button>}
              {!item.canceled && <Button className="ghost max-[700px]:min-h-target-coarse" onClick={onCancel}>Cancel</Button>}
            </span>
          )}
        </span>
      </div>
      <span
        role="progressbar"
        aria-label={`${item.name} upload`}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={percent(item)}
        className="relative block h-1 w-full overflow-hidden rounded-control bg-selected"
      >
        <span className="absolute inset-y-0 left-0 bg-line-strong" style={{ width: `${(shaded / Math.max(item.size, 1)) * 100}%` }} />
        <span className="absolute inset-y-0 left-0 bg-fg" style={{ width: `${percent(item)}%` }} />
      </span>
    </li>
  )
}

/** A removal that did not finish; `version` is the confirmed version a retry re-sends, or null for no retry.
 * `at` is the row it belongs to when that is not the removed one (a waiting upload the importer claimed). */
type RemoveFailure = { message: string; version: number | null; at?: string }
/** A failure as the page keeps it: with the removed item's title, so it can still be named once its row is gone. */
type KeptFailure = RemoveFailure & { title: string }

/** Send the confirmed removal; on a lost reply read the exact item before saying anything. */
async function settleRemove(id: string, version: number): Promise<RemoveFailure | null> {
  try {
    await removeCandidate(id, version)
    return null
  } catch (error) {
    if (error instanceof UnknownWrite) {
      try {
        await fetchCandidateDetail(id)
      } catch (read) {
        if (read instanceof MediaApiError && read.status === 404) return null
      }
      return { message: "Couldn't confirm the removal.", version }
    }
    if (error instanceof MediaApiError) {
      switch (error.code) {
        case 'import_started': {
          // The upload is an import now: name the next step on the row it became.
          const at = await readUpload(id).then((view) => view.candidate_id, () => null)
          return at
            ? { message: 'Import started. Remove it here to delete it.', version: null, at }
            : { message: 'Import started. Remove it from its row in Library to delete it.', version: null }
        }
        case 'media_changed':
          return {
            message: 'Files changed on disk and were kept.',
            version: null,
          }
        case 'version_conflict':
          return {
            message: 'This item changed. Check it and try again.',
            version: null,
          }
        case 'removal_pending':
        case 'item_busy':
        case 'media_unavailable':
          return { message: "Removal didn't finish.", version }
        default:
          return { message: mediaErrorMessage(error), version: null }
      }
    }
    return { message: "Couldn't remove.", version }
  }
}

const rowMain = (id: string) => document.querySelector<HTMLElement>(`[data-row-main="${CSS.escape(id)}"]`)

/** After a removal: the next row, else the previous one, else the page heading. */
function focusAfter(id: string): HTMLElement | null {
  const rows = [...document.querySelectorAll<HTMLElement>('[data-row-main]')]
  const at = rows.findIndex((el) => el.dataset.rowMain === id)
  return rows[at + 1] ?? rows[at - 1] ?? document.querySelector<HTMLElement>('main.media h1')
}

function rowState(row: LibraryRow): string {
  if (row.issue === 'removal_pending' || row.issue === 'media_changed') return issueLabel(row.issue) ?? ''
  if (row.state === 'imported') return 'Imported'
  if (row.state === 'waiting') return 'Waiting to import'
  if (row.state === 'importing') return issueLabel(row.issue) ?? 'Importing'
  return issueLabel(row.issue) ?? 'Needs review'
}

function fileSummary(row: LibraryRow): string {
  return `${row.file_count} ${row.file_count === 1 ? 'file' : 'files'} · ${formatBinaryBytes(row.total_bytes)}`
}

// A row and its actions box, when the actions take their own line under the facts on a narrow screen.
const stackBelow480 = ['max-[480px]:flex-col max-[480px]:items-stretch max-[480px]:gap-1', 'max-[480px]:justify-end']
const stackBelow360 = ['max-[360px]:flex-col max-[360px]:items-stretch max-[360px]:gap-1', 'max-[360px]:justify-end']
const noStack = ['', '']

function MediaRow({
  row,
  open,
  onToggle,
  draftStore,
  onMutated,
  failure,
  retrying,
  onRemove,
  onRetryRemove,
  jellyfinUp,
}: {
  row: LibraryRow
  open: boolean
  onToggle: () => void
  draftStore: React.RefObject<Map<string, CandidateDraft>>
  onMutated: () => void
  failure: RemoveFailure | undefined
  retrying: boolean
  onRemove: () => void
  onRetryRemove: (version: number) => void
  /** False while Jellyfin can't be reached: its links would only fail, and the page's alert says why. */
  jellyfinUp: boolean
}) {
  const paneId = useId()
  const url = jellyfinUp && row.jellyfin_url && isSafeExternalHttpUrl(row.jellyfin_url) ? row.jellyfin_url : null
  const blocked = row.issue === 'space_reserve' || row.issue === 'removal_pending' || row.issue === 'media_changed'
  const retryVersion = failure ? failure.version : row.issue === 'removal_pending' ? row.version : null
  const review = row.state === 'review'
  // An imported row's time sits next to its state, unless a hold names the state.
  const importedAt = row.state === 'imported' && row.issue === null ? row.imported_at : null
  const facts = (
    <>
      <span className="min-w-0 text-sm text-fg wrap-anywhere">
        {row.title}
        {row.year !== null && <span className="ml-1.5 text-muted tabular-nums">({row.year})</span>}
      </span>
      <span className="text-xs text-muted">
        <span className={blocked || review ? 'text-orange' : undefined}>{rowState(row)}</span>
        {importedAt && <> <Ago iso={importedAt} /></>}
        <span className="tabular-nums"> · {fileSummary(row)}</span>
      </span>
      {row.delivery_problems.map((problem) => (
        <span key={problem.kind} className="text-xs text-danger wrap-anywhere">
          {outboxKindLabel(problem.kind)}: {outboxErrorLabel(problem.code)} · next retry <Until iso={problem.next_attempt_at} />
        </span>
      ))}
      {row.folder && (
        <span className="text-xs text-muted wrap-anywhere">
          {row.state === 'imported' ? 'Library folder' : 'Planned folder'} <code className="text-fg">{row.folder}</code>
        </span>
      )}
      {row.files.length > 0 && (
        <ul className="m-0 mt-0.5 flex list-none flex-wrap gap-x-3 gap-y-1 p-0 text-xs" aria-label="Files">
          {row.files.map((file, index) => (
            <li key={`${file.kind}-${file.name}-${index}`} className="inline-flex min-w-0 max-w-full items-center gap-1.5 text-fg">
              <StatusBadge tone="neutral">{file.kind}</StatusBadge>
              <span className="min-w-0 wrap-anywhere">{file.name}</span>
            </li>
          ))}
          {row.files_truncated && (
            <li className="text-muted tabular-nums">
              first {row.files.length} of {row.file_count}
            </li>
          )}
        </ul>
      )}
    </>
  )
  // Review rows open their import editor; every other row shows all it has here.
  const main = review ? (
    <button
      type="button"
      className="m-0 flex min-h-target-pointer min-w-0 flex-1 cursor-pointer appearance-none flex-col items-start gap-0.5 rounded-control border-0 bg-transparent p-0 py-1 text-left font-mono text-fg outline-none focus-visible:focus-indicator max-[700px]:min-h-target-coarse"
      aria-expanded={open}
      aria-controls={paneId}
      data-row-main={row.id}
      onClick={onToggle}
    >
      {facts}
    </button>
  ) : (
    <div
      tabIndex={-1}
      data-row-main={row.id}
      className="flex min-h-target-pointer min-w-0 flex-1 flex-col items-start justify-center gap-0.5 rounded-control py-1 outline-none focus-visible:focus-indicator max-[700px]:min-h-target-coarse"
    >
      {facts}
    </div>
  )
  const actions = [
    review && (
      <Button key="review" className="max-[700px]:min-h-target-coarse" aria-expanded={open} aria-controls={paneId} onClick={onToggle}>
        {open ? 'Close' : 'Review'}
      </Button>
    ),
    row.state === 'imported' &&
      (url ? (
        <a
          key="jellyfin"
          className="inline-flex min-h-target-pointer items-center gap-1 rounded-control border border-line-strong px-2 text-fg no-underline outline-none focus-visible:focus-indicator max-[700px]:min-h-target-coarse"
          href={url}
          target="_blank"
          rel="noopener noreferrer"
          aria-label={`Open ${row.title}${row.year !== null ? ` (${row.year})` : ''} in Jellyfin`}
        >
          Jellyfin <Glyph name="open-page" />
        </a>
      ) : row.link_state === 'pending' ? (
        <span key="jellyfin" className="text-muted">Link pending</span>
      ) : null),
    retryVersion !== null && (
      <Button
        key="retry"
        className="max-[700px]:min-h-target-coarse"
        data-row-retry={row.id}
        busy={retrying}
        onClick={() => onRetryRemove(retryVersion)}
      >
        Retry
      </Button>
    ),
    row.can_remove && retryVersion === null && (
      <Menu
        key="menu"
        label={`${row.title} actions`}
        trigger={
          <IconButton
            className="max-[700px]:min-h-target-coarse max-[700px]:min-w-target-coarse"
            aria-label={`${row.title} actions`}
            title="Actions"
          >
            <Glyph name="more" />
          </IconButton>
        }
      >
        <button type="button" onClick={onRemove}>
          Remove…
        </button>
      </Menu>
    ),
  ].filter(Boolean)
  // On a phone a row's actions take their own line when there are several. One stays beside the facts while it is
  // the icon-sized menu, or while the screen leaves the facts room beside a text action.
  const iconOnly = actions.length === 1 && row.can_remove && retryVersion === null
  const [rowStack, actionStack] = actions.length > 1 ? stackBelow480 : actions.length === 1 && !iconOnly ? stackBelow360 : noStack
  return (
    <li className="border-b border-line-soft">
      <div className={`flex min-w-0 items-center justify-between gap-3 px-3 py-1.5 font-mono ${rowStack}`}>
        {main}
        {actions.length > 0 && <span className={`flex shrink-0 items-center gap-2 text-xs ${actionStack}`}>{actions}</span>}
      </div>
      {failure && failure.message.replace(/\.$/, '') !== rowState(row) && (
        <p className="m-0 px-3 pb-2 font-mono text-xs text-danger" role="alert">
          {failure.message}
        </p>
      )}
      {review && open && (
        <div id={paneId} className="px-3 pb-4">
          <MediaItemPane candidateId={row.id} draftStore={draftStore} onMutated={onMutated} />
        </div>
      )}
    </li>
  )
}

function RemoveDialog({
  row,
  onClose,
  onDone,
}: {
  row: LibraryRow
  onClose: () => void
  onDone: (failure: RemoveFailure | null) => void
}) {
  const [busy, setBusy] = useState(false)
  const next = useRef<HTMLElement | null>(null)
  const what =
    row.state === 'imported'
      ? 'This deletes the movie files from the media drive and removes the movie from the library.'
      : row.file_count === 1
        ? 'This deletes this file from the media drive.'
        : 'This deletes these files from the media drive.'
  return (
    <Dialog
      open
      title={`Remove “${row.title}”?`}
      description={`${what} It can't be undone.`}
      intent="danger"
      busy={busy}
      closeLabel="Cancel"
      onOpenChange={onClose}
      // Back to the opener (the row's actions button) while the row stays; after a removal, the next row.
      finalFocus={(opener) => next.current ?? opener ?? rowMain(row.id) ?? false}
    >
      {(cancel, complete) => (
        <div className="actions dialog-actions mt-2.5 flex flex-wrap items-center gap-1.5">
          {cancel}
          <Button
            className="danger"
            busy={busy}
            onClick={async () => {
              setBusy(true)
              const failure = await settleRemove(row.id, row.version)
              setBusy(false)
              if (!failure) next.current = focusAfter(row.id)
              complete(() => onDone(failure))
            }}
          >
            {busy ? 'Removing…' : 'Remove'}
          </Button>
        </div>
      )}
    </Dialog>
  )
}

// Each section owns its window. Every read (poll, focus, mutation refetch, or More)
// fetches the whole window again from its first row at the size wanted when it starts.
// More and a mutation refetch cancel an in-flight read, so a result for an older size
// never lands; a failed More keeps the loaded rows and retries locally.
function useLibrarySection(section: SectionKey, uploading: boolean) {
  const size = useRef(LIBRARY_PAGE)
  const [wanted, setWanted] = useState(LIBRARY_PAGE)
  const query = useQuery({
    ...libraryWindowQuery(section, size),
    retry: false, // the poll is the retry; show a failed first load at once
    refetchOnWindowFocus: true,
    refetchInterval: (q) => {
      const rows = q.state.data?.items ?? []
      const pending = rows.some((row) => row.state === 'importing' || row.link_state === 'pending')
      return uploading || pending ? ACTIVE_POLL_MS : IDLE_POLL_MS
    },
  })
  const { data, error, isFetching, refetch } = query
  const short = data !== undefined && data.size < wanted
  return {
    query,
    rows: data?.items ?? [],
    next: data?.next_after ?? null,
    moreBusy: short && isFetching,
    moreFailed: short && !isFetching && error != null,
    more() {
      size.current = (data?.items.length ?? 0) + LIBRARY_PAGE
      setWanted(size.current)
      void refetch({ cancelRefetch: true })
    },
  }
}

export function Component() {
  const queryClient = useQueryClient()
  const params = useUrlParams()
  const selected = params.get('id')
  const draftStore = useRef<Map<string, CandidateDraft>>(new Map())
  const fileInput = useRef<HTMLInputElement>(null)
  const [dragging, setDragging] = useState(false)
  const [confirming, setConfirming] = useState<LibraryRow | null>(null)
  const [failures, setFailures] = useState<Record<string, KeptFailure>>({})
  const [retrying, setRetrying] = useState<string | null>(null)
  const landOn = useRef<string | null>(null)

  const refresh = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: ['media', 'library'] })
  }, [queryClient])

  const removed = ({ id, title }: LibraryRow, failure: RemoveFailure | null) => {
    const at = failure?.at ?? id
    setFailures(({ [id]: _old, [at]: _other, ...rest }) => (failure ? { ...rest, [at]: { ...failure, title } } : rest))
    if (at !== id) {
      // The row was replaced by the import it became: land on that row once it shows.
      landOn.current = at
      refresh()
      return
    }
    // A retry button takes the place of the row's actions menu, the opener focus went back to.
    if (failure && failure.version !== null) landOn.current = id
    if (!failure) {
      queryClient.setQueriesData<LibraryWindow>(
        { queryKey: ['media', 'library'] },
        (page) => page && { ...page, items: page.items.filter((row) => row.id !== id) },
      )
      if (selected === id) void setUrlParams({ id: null }, { push: false })
    }
    refresh()
  }

  const retryRemove = async (row: LibraryRow, version: number) => {
    setRetrying(row.id)
    const failure = await settleRemove(row.id, version)
    setRetrying(null)
    if (!failure) focusAfter(row.id)?.focus()
    removed(row, failure)
  }

  const uploads = useUploadQueue(refresh)
  const anyUploads = uploads.items.length > 0

  const review = useLibrarySection('review', anyUploads)
  const library = useLibrarySection('library', anyUploads)
  const sections = { review: review.rows, library: library.rows }
  useEffect(() => {
    const id = landOn.current
    const target = id && (document.querySelector<HTMLElement>(`[data-row-retry="${CSS.escape(id)}"]`) ?? rowMain(id))
    if (!target) return
    landOn.current = null
    target.focus()
  }, [review.rows, library.rows, failures])
  const homeUrl = library.query.data?.jellyfin_home_url ?? review.query.data?.jellyfin_home_url ?? null
  const status = useQuery({
    queryKey: ['media', 'status'],
    queryFn: ({ signal }) => fetchMediaStatus(signal),
    retry: false,
    refetchOnWindowFocus: true,
    refetchInterval: IDLE_POLL_MS,
  })
  const problems = status.data ? mediaProblems(status.data) : []
  // Media refuses every upload while the drive is paused, so Add media and drops wait; the drive's alert says why.
  const paused = status.data ? drivePaused(status.data) : false
  const pausedReason = useId()
  // While Jellyfin can't be reached its links would only fail; the alert above the lists says why.
  const jellyfinUp = status.data?.jellyfin.state !== 'unreachable'
  const loading = review.query.isLoading || library.query.isLoading
  const failed = (review.query.isError && !review.query.data) || (library.query.isError && !library.query.data)
  const loaded = review.query.data !== undefined && library.query.data !== undefined

  const toggle = (id: string) => void setUrlParams({ id: selected === id ? null : id }, { push: false })

  // A file dropped outside the drop zone (sidebar, top bar) is ignored instead of opening in the tab and leaving the page.
  useEffect(() => {
    const ignore = (event: globalThis.DragEvent) => {
      if (event.defaultPrevented || !event.dataTransfer?.types.includes('Files')) return
      event.preventDefault()
      event.dataTransfer.dropEffect = 'none'
    }
    window.addEventListener('dragover', ignore)
    window.addEventListener('drop', ignore)
    return () => {
      window.removeEventListener('dragover', ignore)
      window.removeEventListener('drop', ignore)
    }
  }, [])

  const onDrop = (event: DragEvent) => {
    event.preventDefault()
    setDragging(false)
    if (!paused && event.dataTransfer.files.length) uploads.add(Array.from(event.dataTransfer.files))
  }

  const headerActions = (
    <div className="flex items-center gap-2">
      {jellyfinUp && homeUrl && isSafeExternalHttpUrl(homeUrl) && (
        <a
          className="inline-flex min-h-target-pointer items-center gap-1 rounded-control px-2 font-mono text-sm text-fg no-underline outline-none focus-visible:focus-indicator max-[700px]:min-h-target-coarse"
          href={homeUrl}
          target="_blank"
          rel="noopener noreferrer"
        >
          Jellyfin <Glyph name="open-page" />
        </a>
      )}
      <Button
        className="primary max-[700px]:min-h-target-coarse"
        aria-disabled={paused || undefined}
        aria-describedby={paused ? pausedReason : undefined}
        onClick={() => {
          if (!paused) fileInput.current?.click()
        }}
      >
        Add media
      </Button>
      <input
        ref={fileInput}
        type="file"
        multiple
        accept=".mkv,.mp4,.m4v,.avi,.mov,video/*"
        className="hidden"
        tabIndex={-1}
        aria-hidden="true"
        onChange={(event) => {
          if (event.target.files?.length) uploads.add(Array.from(event.target.files))
          event.target.value = ''
        }}
      />
    </div>
  )

  const known = sections.review.some((r) => r.id === selected) || sections.library.some((r) => r.id === selected)
  // A removal message whose row is gone from the loaded rows (the import it became is not
  // loaded yet, or could not be read) stays on the page, so its next step is never lost.
  const shown = (id: string) => sections.review.some((r) => r.id === id) || sections.library.some((r) => r.id === id)
  const orphaned = loaded ? Object.entries(failures).filter(([id]) => !shown(id)) : []
  const empty = loaded && !anyUploads && sections.review.length === 0 && sections.library.length === 0

  const renderSection = (key: SectionKey, title: string, section: ReturnType<typeof useLibrarySection>) => {
    const rows = section.rows
    return (
      rows.length > 0 && (
        <section aria-labelledby={`media-${key}`} className="mt-5">
          <h2 id={`media-${key}`} className="m-0 mb-1 px-3 font-mono text-xs font-normal text-muted">
            {title}
          </h2>
          <ul className="m-0 list-none border-t border-line-soft p-0">
            {rows.map((row) => (
              <MediaRow
                key={row.id}
                row={row}
                open={selected === row.id}
                onToggle={() => toggle(row.id)}
                draftStore={draftStore}
                onMutated={refresh}
                failure={failures[row.id]}
                retrying={retrying === row.id}
                onRemove={() => setConfirming(row)}
                onRetryRemove={(version) => void retryRemove(row, version)}
                jellyfinUp={jellyfinUp}
              />
            ))}
          </ul>
          {section.moreFailed ? (
            <p className="m-0 mt-2 px-3 font-mono text-xs text-danger" role="alert">
              Couldn't load more. <Button onClick={section.more}>Retry</Button>
            </p>
          ) : (
            section.next && (
              <Button className="ghost mt-2 max-[700px]:min-h-target-coarse" busy={section.moreBusy} onClick={section.more}>
                Show more
              </Button>
            )
          )}
        </section>
      )
    )
  }

  return (
    <main
      className={`media mx-auto box-border flex min-h-full w-full max-w-data flex-col px-12 pt-6 pb-12 max-[900px]:px-5 max-[700px]:pt-3 ${dragging ? 'outline outline-1 -outline-offset-8 outline-fg' : ''}`}
      onDragOver={(event) => {
        if (!event.dataTransfer.types.includes('Files')) return
        // always cancel a file drag: otherwise the browser opens the dropped file in the tab
        event.preventDefault()
        if (paused) {
          event.dataTransfer.dropEffect = 'none'
          return
        }
        setDragging(true)
      }}
      onDragLeave={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setDragging(false)
      }}
      onDrop={onDrop}
    >
      <title>media · neenmachine</title>
      <PageHeader
        title="Media"
        description={
          <>
            Or copy each video with its subtitles into <code>incoming</code> on the media drive; each file imports after it stops changing.
          </>
        }
        action={headerActions}
      />

      {(problems.length > 0 || (status.isError && !status.isFetching)) && (
        <Note tone={problems.some((p) => p.tone === 'danger') || problems.length === 0 ? 'danger' : 'warn'} role="alert" className="mt-5 max-w-none!">
          <ul className="m-0 flex list-none flex-col gap-1 p-0 text-xs">
            {problems.length ? problems.map((p, index) => <li key={p.text} id={paused && index === 0 ? pausedReason : undefined}>{p.text}</li>) : <li>Couldn't check the media drive and Jellyfin.</li>}
          </ul>
          <Button className="mt-2" busy={status.isFetching} onClick={() => void status.refetch()}>
            Retry
          </Button>
        </Note>
      )}

      {anyUploads && (
        <section aria-label="Adding" className="mt-5">
          <ul className="m-0 list-none border-t border-line-soft p-0">
            {uploads.items.map((item) => (
              <UploadRow
                key={item.key}
                item={item}
                onCancel={() => uploads.cancel(item.key)}
                onRetry={() => uploads.retry(item.key)}
                onDismiss={() => uploads.dismiss(item.key)}
              />
            ))}
          </ul>
        </section>
      )}

      {orphaned.length > 0 && (
        <Note tone="danger" className="mt-5 max-w-none!">
          <ul className="m-0 flex list-none flex-col gap-1 p-0 text-xs">
            {orphaned.map(([id, failure]) => (
              <li key={id} className="flex flex-wrap items-center gap-x-2 gap-y-1">
                <span className="min-w-0 wrap-anywhere">
                  {failure.title}: {failure.message}
                </span>
                <Button
                  className="ghost max-[700px]:min-h-target-coarse"
                  onClick={() => setFailures(({ [id]: _gone, ...rest }) => rest)}
                >
                  Dismiss
                </Button>
              </li>
            ))}
          </ul>
        </Note>
      )}

      {selected && loaded && !known && (
        <section aria-label="Selected item" className="mt-5 border-y border-line-soft px-3 py-3">
          <MediaItemPane candidateId={selected} draftStore={draftStore} onMutated={refresh} />
        </section>
      )}

      {loading && (
        <ul className="mt-5 list-none p-0" aria-hidden="true">
          {Array.from({ length: 4 }, (_, i) => (
            <li key={i} className="border-b border-line-soft px-3 py-3">
              <span className="block h-2 w-48 bg-line-strong" />
            </li>
          ))}
        </ul>
      )}

      {failed && (
        <Note tone="danger" role="alert" className="mt-5 max-w-none!">
          <p className="m-0 text-xs">
            Couldn't load media.{' '}
            <Button onClick={() => void Promise.all([review.query.refetch(), library.query.refetch()])}>Retry</Button>
          </p>
        </Note>
      )}

      {empty && <p className="mt-8 px-3 font-mono text-sm text-muted">No media yet. Add a video, or drop one here.</p>}

      {renderSection('review', 'Needs review', review)}
      {renderSection('library', 'Library', library)}
      {confirming && (
        <RemoveDialog
          key={confirming.id}
          row={confirming}
          onClose={() => setConfirming(null)}
          onDone={(failure) => removed(confirming, failure)}
        />
      )}
    </main>
  )
}
