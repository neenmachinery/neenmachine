import { useQuery, useQueryClient } from '@tanstack/react-query'
import { type DragEvent, useCallback, useEffect, useId, useMemo, useRef, useState } from 'react'
import { UnknownWrite } from '../api'
import { Dialog, openDialog } from '../Dialog'
import { Button, Glyph, IconButton, Menu, Note, PageHeader } from '../ui'
import { setUrlParams, useUrlParams } from '../urlParams'
import {
  fetchCandidateDetail,
  fetchLibrary,
  fetchMediaStatus,
  isSafeExternalHttpUrl,
  issueLabel,
  type LibraryPage,
  type LibraryRow,
  MediaApiError,
  mediaErrorMessage,
  removeCandidate,
  rootReasonLabel,
} from './mediaApi'
import { type CandidateDraft, MediaItemPane } from './mediaItem'
import { type UploadItem, useUploadQueue } from './mediaUpload'

const ACTIVE_POLL_MS = 5_000
const IDLE_POLL_MS = 60_000

type SectionKey = 'review' | 'library'

function percent(item: UploadItem): number {
  return item.size > 0 ? Math.floor((item.committed / item.size) * 100) : 100
}

function UploadRow({ item, onCancel, onRetry }: { item: UploadItem; onCancel: () => void; onRetry: () => void }) {
  const status =
    item.error ?? (item.phase === 'finishing' ? 'Finishing…' : item.phase === 'waiting' ? 'Waiting…' : `${percent(item)}%`)
  const shaded = Math.min(item.size, item.committed + item.inflight)
  return (
    <li className="flex flex-col gap-1.5 border-b border-line-soft px-3 py-2.5 font-mono text-sm">
      <div className="flex min-w-0 flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
        <span className="min-w-0 wrap-anywhere text-fg">{item.name}</span>
        <span className="flex shrink-0 items-center gap-2">
          <span className={`text-xs tabular-nums ${item.error ? 'text-danger' : 'text-muted'}`} role={item.error ? 'alert' : undefined}>
            {status}
          </span>
          {(item.phase === 'failed' || item.phase === 'blocked') && !item.settling && <Button className="max-[700px]:min-h-target-coarse" onClick={onRetry}>Retry</Button>}
          <Button className="ghost max-[700px]:min-h-target-coarse" onClick={onCancel}>Cancel</Button>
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

/** A removal that did not finish; `version` is the confirmed version a retry re-sends, or null for no retry. */
type RemoveFailure = { message: string; version: number | null }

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
  if (row.state === 'importing') return issueLabel(row.issue) ?? 'Importing'
  return issueLabel(row.issue) ?? 'Needs review'
}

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
}) {
  const paneId = useId()
  const url = row.jellyfin_url && isSafeExternalHttpUrl(row.jellyfin_url) ? row.jellyfin_url : null
  const blocked = row.issue === 'space_reserve' || row.issue === 'removal_pending' || row.issue === 'media_changed'
  const retryVersion = failure ? failure.version : row.issue === 'removal_pending' ? row.version : null
  return (
    <li className="border-b border-line-soft">
      <div className="flex min-w-0 items-center justify-between gap-3 px-3 py-1.5 font-mono">
        <button
          type="button"
          className="m-0 flex min-h-target-pointer min-w-0 flex-1 cursor-pointer appearance-none flex-col items-start gap-0.5 rounded-control border-0 bg-transparent p-0 py-1 text-left font-mono text-fg outline-none focus-visible:focus-indicator max-[700px]:min-h-target-coarse"
          aria-expanded={open}
          aria-controls={paneId}
          data-row-main={row.id}
          onClick={onToggle}
        >
          <span className="min-w-0 text-sm text-fg wrap-anywhere">
            {row.title}
            {row.year !== null && <span className="ml-1.5 text-muted tabular-nums">({row.year})</span>}
          </span>
          <span className={`text-xs ${blocked || row.state === 'review' ? 'text-orange' : 'text-muted'}`}>{rowState(row)}</span>
        </button>
        <span className="flex shrink-0 items-center gap-2 text-xs">
          {row.state === 'review' && (
            <Button className="max-[700px]:min-h-target-coarse" aria-expanded={open} aria-controls={paneId} onClick={onToggle}>
              {open ? 'Close' : 'Review'}
            </Button>
          )}
          {row.state === 'imported' &&
            (url ? (
              <a
                className="inline-flex min-h-target-pointer items-center gap-1 rounded-control border border-line-strong px-2 text-fg no-underline outline-none focus-visible:focus-indicator max-[700px]:min-h-target-coarse"
                href={url}
                target="_blank"
                rel="noopener noreferrer"
              >
                Jellyfin <Glyph name="open-page" />
              </a>
            ) : row.link_state === 'pending' ? (
              <span className="text-muted">Link pending</span>
            ) : null)}
          {retryVersion !== null && (
            <Button
              className="max-[700px]:min-h-target-coarse"
              busy={retrying}
              onClick={() => onRetryRemove(retryVersion)}
            >
              Retry
            </Button>
          )}
          {row.can_remove && retryVersion === null && (
            <Menu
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
          )}
        </span>
      </div>
      {failure && failure.message.replace(/\.$/, '') !== rowState(row) && (
        <p className="m-0 px-3 pb-2 font-mono text-xs text-danger" role="alert">
          {failure.message}
        </p>
      )}
      {open && (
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
      finalFocus={() => next.current ?? rowMain(row.id) ?? false}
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

function DetailsDialog({ homeUrl }: { homeUrl: string | null }) {
  const [open, setOpen] = useState(false)
  const status = useQuery({
    queryKey: ['media', 'status'],
    queryFn: ({ signal }) => fetchMediaStatus(signal),
    enabled: open,
    gcTime: 0,
    retry: false,
  })
  const s = status.data
  return (
    <>
      <Button className="ghost max-[700px]:min-h-target-coarse" onClick={(event) => openDialog(event, () => setOpen(true))}>
        Details
      </Button>
      <Dialog open={open} onOpenChange={setOpen} title="Media details" closeLabel="Close">
        {() => (
          <div className="flex flex-col gap-3 font-mono text-sm">
            {status.isLoading && <p className="m-0 text-muted" role="status">Loading…</p>}
            {status.isError && (
              <p className="m-0 text-danger" role="alert">
                {mediaErrorMessage(status.error)} <Button onClick={() => void status.refetch()}>Retry</Button>
              </p>
            )}
            {s && (
              <dl className="m-0 grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-1">
                <dt className="text-muted">Media folder</dt>
                <dd className="m-0 wrap-anywhere">{s.root.readiness === 'ready' ? 'Ready' : rootReasonLabel(s.root.reason)}</dd>
                <dt className="text-muted">Jellyfin</dt>
                <dd className="m-0 wrap-anywhere">{s.jellyfin.state === 'reachable' ? 'Connected' : 'Not connected'}</dd>
              </dl>
            )}
            {homeUrl && isSafeExternalHttpUrl(homeUrl) && (
              <a className="text-fg" href={homeUrl} target="_blank" rel="noopener noreferrer">
                Open Jellyfin <Glyph name="open-page" />
              </a>
            )}
            <p className="m-0 text-muted">
              To add from Finder, copy videos with their subtitle files into the <code>incoming</code> folder of the
              media drive. Each one imports after it stops changing.
            </p>
          </div>
        )}
      </Dialog>
    </>
  )
}

export function Component() {
  const queryClient = useQueryClient()
  const params = useUrlParams()
  const selected = params.get('id')
  const draftStore = useRef<Map<string, CandidateDraft>>(new Map())
  const fileInput = useRef<HTMLInputElement>(null)
  const [dragging, setDragging] = useState(false)
  const [more, setMore] = useState<Record<SectionKey, LibraryRow[]>>({ review: [], library: [] })
  const [cursors, setCursors] = useState<Record<SectionKey, string | null>>({ review: null, library: null })
  const [loadingMore, setLoadingMore] = useState<SectionKey | null>(null)

  const [confirming, setConfirming] = useState<LibraryRow | null>(null)
  const [failures, setFailures] = useState<Record<string, RemoveFailure>>({})
  const [retrying, setRetrying] = useState<string | null>(null)

  const refresh = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: ['media', 'library'] })
  }, [queryClient])

  const removed = (id: string, failure: RemoveFailure | null) => {
    setFailures(({ [id]: _old, ...rest }) => (failure ? { ...rest, [id]: failure } : rest))
    if (!failure) {
      const drop = (rows: LibraryRow[]) => rows.filter((row) => row.id !== id)
      queryClient.setQueryData<LibraryPage>(
        ['media', 'library'],
        (page) =>
          page && {
            ...page,
            review: { ...page.review, items: drop(page.review.items) },
            library: { ...page.library, items: drop(page.library.items) },
          },
      )
      setMore((prev) => ({
        review: drop(prev.review),
        library: drop(prev.library),
      }))
      if (selected === id) void setUrlParams({ id: null }, { push: false })
    }
    refresh()
  }

  const retryRemove = async (id: string, version: number) => {
    setRetrying(id)
    const failure = await settleRemove(id, version)
    setRetrying(null)
    if (!failure) focusAfter(id)?.focus()
    removed(id, failure)
  }

  const uploads = useUploadQueue(refresh)
  const anyUploads = uploads.items.length > 0

  const library = useQuery({
    queryKey: ['media', 'library'],
    queryFn: ({ signal }) => fetchLibrary({}, signal),
    retry: false, // the poll is the retry; show a failed first load at once
    refetchOnWindowFocus: true,
    refetchInterval: (query) => {
      const data = query.state.data as LibraryPage | undefined
      const importing = data?.library.items.some((row) => row.state === 'importing' || row.link_state === 'pending')
      return anyUploads || importing ? ACTIVE_POLL_MS : IDLE_POLL_MS
    },
  })

  // A refetched first page resets any later pages: cursors are only valid from the page they came from.
  useEffect(() => {
    if (!library.data) return
    setMore({ review: [], library: [] })
    setCursors({ review: library.data.review.next_after, library: library.data.library.next_after })
  }, [library.data])

  const sections = useMemo(() => {
    const data = library.data
    const merge = (key: SectionKey) => {
      const seen = new Set<string>()
      return [...(data?.[key].items ?? []), ...more[key]].filter((row) => !seen.has(row.id) && !!seen.add(row.id))
    }
    return { review: merge('review'), library: merge('library') }
  }, [library.data, more])

  const loadMore = async (section: SectionKey) => {
    const after = cursors[section]
    if (!after) return
    setLoadingMore(section)
    try {
      const page = await fetchLibrary(section === 'review' ? { reviewAfter: after } : { libraryAfter: after })
      setMore((prev) => ({ ...prev, [section]: [...prev[section], ...page[section].items] }))
      setCursors((prev) => ({ ...prev, [section]: page[section].next_after }))
    } finally {
      setLoadingMore(null)
    }
  }

  const toggle = (id: string) => void setUrlParams({ id: selected === id ? null : id }, { push: false })

  const onDrop = (event: DragEvent) => {
    event.preventDefault()
    setDragging(false)
    if (event.dataTransfer.files.length) uploads.add(Array.from(event.dataTransfer.files))
  }

  const headerActions = (
    <div className="flex items-center gap-2">
      <DetailsDialog homeUrl={library.data?.jellyfin_home_url ?? null} />
      <Button className="primary max-[700px]:min-h-target-coarse" onClick={() => fileInput.current?.click()}>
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
  const empty = library.isSuccess && !anyUploads && sections.review.length === 0 && sections.library.length === 0

  const renderSection = (key: SectionKey, title: string, rows: LibraryRow[]) =>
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
              onRetryRemove={(version) => void retryRemove(row.id, version)}
            />
          ))}
        </ul>
        {cursors[key] && (
          <Button className="ghost mt-2" busy={loadingMore === key} onClick={() => void loadMore(key)}>
            Show more
          </Button>
        )}
      </section>
    )

  return (
    <main
      className={`media mx-auto box-border flex min-h-full w-full max-w-data flex-col px-12 pt-6 pb-12 max-[900px]:px-5 max-[700px]:pt-3 ${dragging ? 'outline outline-1 -outline-offset-8 outline-fg' : ''}`}
      onDragOver={(event) => {
        if (!event.dataTransfer.types.includes('Files')) return
        event.preventDefault()
        setDragging(true)
      }}
      onDragLeave={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setDragging(false)
      }}
      onDrop={onDrop}
    >
      <title>media · neenmachine</title>
      <PageHeader title="Media" description="Your movie library." action={headerActions} />

      {anyUploads && (
        <section aria-label="Adding" className="mt-5">
          <ul className="m-0 list-none border-t border-line-soft p-0">
            {uploads.items.map((item) => (
              <UploadRow
                key={item.key}
                item={item}
                onCancel={() => void uploads.cancel(item.key)}
                onRetry={() => uploads.retry(item.key)}
              />
            ))}
          </ul>
        </section>
      )}

      {selected && library.isSuccess && !known && (
        <section aria-label="Selected item" className="mt-5 border-y border-line-soft px-3 py-3">
          <MediaItemPane candidateId={selected} draftStore={draftStore} onMutated={refresh} />
        </section>
      )}

      {library.isLoading && (
        <ul className="mt-5 list-none p-0" aria-hidden="true">
          {Array.from({ length: 4 }, (_, i) => (
            <li key={i} className="border-b border-line-soft px-3 py-3">
              <span className="block h-2 w-48 bg-line-strong" />
            </li>
          ))}
        </ul>
      )}

      {library.isError && !library.data && (
        <Note tone="danger" role="alert" className="mt-5 max-w-none!">
          <p className="m-0 text-xs">
            Couldn't load media. <Button onClick={() => void library.refetch()}>Retry</Button>
          </p>
        </Note>
      )}

      {empty && <p className="mt-8 px-3 font-mono text-sm text-muted">No media yet. Add a video, or drop one here.</p>}

      {renderSection('review', 'Needs review', sections.review)}
      {renderSection('library', 'Library', sections.library)}
      {confirming && (
        <RemoveDialog
          key={confirming.id}
          row={confirming}
          onClose={() => setConfirming(null)}
          onDone={(failure) => removed(confirming.id, failure)}
        />
      )}
    </main>
  )
}
