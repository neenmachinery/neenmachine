import { useQuery, useQueryClient } from '@tanstack/react-query'
import { type DragEvent, useCallback, useId, useRef, useState } from 'react'
import { Dialog, openDialog } from '../Dialog'
import { Button, Glyph, Note, PageHeader } from '../ui'
import { setUrlParams, useUrlParams } from '../urlParams'
import {
  LIBRARY_PAGE,
  libraryWindowQuery,
  fetchMediaStatus,
  isSafeExternalHttpUrl,
  issueLabel,
  type LibraryRow,
  mediaErrorMessage,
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

function uploadStatus(item: UploadItem): string {
  if (item.error) return item.error
  if (item.phase === 'canceling') return 'Canceling…'
  if (item.phase === 'finishing') return 'Finishing…'
  if (item.phase === 'waiting') return 'Waiting…'
  return `${percent(item)}%`
}

function UploadRow({ item, onCancel, onRetry }: { item: UploadItem; onCancel: () => void; onRetry: () => void }) {
  const shaded = Math.min(item.size, item.committed + item.inflight)
  const canceling = item.phase === 'canceling'
  return (
    <li className="flex min-w-0 flex-col gap-1.5 border-b border-line-soft px-3 py-2.5 font-mono text-sm">
      {/* Name, status, and actions wrap as units: a long error never pushes an action off screen. */}
      <div className="flex min-w-0 flex-wrap items-center justify-between gap-x-3 gap-y-1">
        <span className="min-w-0 flex-[1_1_12rem] wrap-anywhere text-fg">{item.name}</span>
        <span className="flex min-w-0 max-w-full flex-wrap items-center justify-end gap-x-2 gap-y-1">
          <span className={`min-w-0 wrap-anywhere text-xs tabular-nums ${item.error ? 'text-danger' : 'text-muted'}`} role={item.error ? 'alert' : undefined}>
            {uploadStatus(item)}
          </span>
          {!canceling && (
            <span className="flex shrink-0 items-center gap-2">
              {(item.phase === 'failed' || item.phase === 'blocked') && !item.settling && <Button className="max-[700px]:min-h-target-coarse" onClick={onRetry}>Retry</Button>}
              <Button className="ghost max-[700px]:min-h-target-coarse" onClick={onCancel}>Cancel</Button>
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

function rowState(row: LibraryRow): string {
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
}: {
  row: LibraryRow
  open: boolean
  onToggle: () => void
  draftStore: React.RefObject<Map<string, CandidateDraft>>
  onMutated: () => void
}) {
  const paneId = useId()
  const url = row.jellyfin_url && isSafeExternalHttpUrl(row.jellyfin_url) ? row.jellyfin_url : null
  const blocked = row.issue === 'space_reserve'
  return (
    <li className="border-b border-line-soft">
      <div className="flex min-w-0 items-center justify-between gap-3 px-3 py-1.5 font-mono">
        <button
          type="button"
          className="m-0 flex min-h-target-pointer min-w-0 flex-1 cursor-pointer appearance-none flex-col items-start gap-0.5 rounded-control border-0 bg-transparent p-0 py-1 text-left font-mono text-fg outline-none focus-visible:focus-indicator max-[700px]:min-h-target-coarse"
          aria-expanded={open}
          aria-controls={paneId}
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
        </span>
      </div>
      {open && (
        <div id={paneId} className="px-3 pb-4">
          <MediaItemPane candidateId={row.id} draftStore={draftStore} onMutated={onMutated} />
        </div>
      )}
    </li>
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
  const refresh = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: ['media', 'library'] })
  }, [queryClient])

  const uploads = useUploadQueue(refresh)
  const anyUploads = uploads.items.length > 0

  const review = useLibrarySection('review', anyUploads)
  const library = useLibrarySection('library', anyUploads)
  const sections = { review: review.rows, library: library.rows }
  const homeUrl = library.query.data?.jellyfin_home_url ?? review.query.data?.jellyfin_home_url ?? null
  const loading = review.query.isLoading || library.query.isLoading
  const failed = (review.query.isError && !review.query.data) || (library.query.isError && !library.query.data)
  const loaded = review.query.data !== undefined && library.query.data !== undefined

  const toggle = (id: string) => void setUrlParams({ id: selected === id ? null : id }, { push: false })

  const onDrop = (event: DragEvent) => {
    event.preventDefault()
    setDragging(false)
    if (event.dataTransfer.files.length) uploads.add(Array.from(event.dataTransfer.files))
  }

  const headerActions = (
    <div className="flex items-center gap-2">
      <DetailsDialog homeUrl={homeUrl} />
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
  const empty = loaded && !anyUploads && sections.review.length === 0 && sections.library.length === 0 && !review.query.data?.incomplete.length

  const renderSection = (key: SectionKey, title: string, section: ReturnType<typeof useLibrarySection>) => {
    const rows = section.rows
    const incomplete = key === 'review' ? (section.query.data?.incomplete ?? []) : []
    return (
      (rows.length > 0 || incomplete.length > 0) && (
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
              />
            ))}
            {incomplete.map((name) => (
              <li key={`incomplete:${name}`} className="border-b border-line-soft px-3 py-2.5 font-mono text-xs text-muted wrap-anywhere">
                Incomplete upload · {name}
              </li>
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
        event.preventDefault()
        setDragging(true)
      }}
      onDragLeave={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setDragging(false)
      }}
      onDrop={onDrop}
    >
      <title>media · neenmachine</title>
      <PageHeader title="Media" action={headerActions} />

      {anyUploads && (
        <section aria-label="Adding" className="mt-5">
          <ul className="m-0 list-none border-t border-line-soft p-0">
            {uploads.items.map((item) => (
              <UploadRow
                key={item.key}
                item={item}
                onCancel={() => uploads.cancel(item.key)}
                onRetry={() => uploads.retry(item.key)}
              />
            ))}
          </ul>
        </section>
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
    </main>
  )
}
