import { SkeletonDetail } from '../Skeleton'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { artifactQuery, artifactWrite, clearRenameDraft, currentFolder, getRenameDraft, isFolderRenaming, moveToTrash, refreshListings, renameFolder, requestRenameReopen, setRenameDraft, takePendingRenameReopen, uploadLimits, useArtifactBrowser, useArtifactChange, useArtifactsOnline, useIsFolderRenaming } from './artifactsQuery'
import { Dialog } from '../Dialog'
import { FilterDisclosure } from '../FilterDisclosure'
import { Publication } from './pagePublication'
import { CurlRecipe, failure, shellQuote } from './artifactCommands'
import { type PointerEvent as ReactPointerEvent, type ReactNode, type Ref, useCallback, useEffect, useEffectEvent, useLayoutEffect, useRef, useState } from 'react'
import { Link, matchPath, useLocation, useNavigate } from 'react-router'
import { useArtifactUploads } from './artifactUploads'
import { ListDetail, phone } from '../ListDetail'
import { usePrefetchTextWorker } from '../textWorker'
import { size } from '../size'
import { notice } from '../notice'
import { shortcuts } from '../shortcuts'
import { buttonStyle, IconButton, NameField, Button, focusList, Glyph, holdsFocus, Icon, ignoreHotkey, Menu, Note, PageHeader, Popover, StatusBadge, useFinderColumns } from '../ui'
import { setUrlParams, useUrlParams, useUrlSearch } from '../urlParams'
import { ArtifactHead, Where } from '../ArtifactPreview'
import { ArtifactView, FolderPicker, useMoveFile } from './artifact'
import { Columns, type FinderFocusIntent, type FolderCommand, type Row, fileRow, folderRow } from './artifactsColumns'
import { type Artifact, type Crumb, type Folder, type Listing, api, folderUrl, kindLabel, selectIn, trashUrl } from './artifactsApi'
import { Trash } from './artifactsTrash'

// The route sets geometry on the existing ContentHeader and ListDetail seams.
export const artifactShell = [
  'artifacts [.content>&]:flex [.content>&]:flex-col [.content>&]:max-w-data [.content>&]:mx-auto [.content>&]:h-full',
  '[.content>&]:p-0 [container:artifacts/inline-size] [&_.list-detail]:flex-1 [&_.list-detail]:min-h-0 [&_.list-column]:h-full',
  '[&_.list-column]:overflow-auto [&_.event-kind_.glyph]:text-muted [&_.form-error:not(:empty)]:mt-[8px] [&>.content-header]:flex-none [&>.content-header_:is(.page-title,h1)]:flex',
  '[&>.content-header_:is(.page-title,h1)]:flex-[1_1_18rem] [&>.content-header_:is(.page-title,h1)]:items-center [&>.content-header_:is(.page-title,h1)]:gap-[4px] [&>.content-header_:is(.page-title,h1)]:min-w-0 [&>.content-header_.page-title>h1]:flex-[0_1_auto]',
  '[&>.content-header>.page-actions]:flex-none [&>.content-header>.page-actions>.button]:whitespace-nowrap pointer-fine:[@container_artifacts_(max-width:1247px)]:[&>.content-header]:flex-wrap pointer-fine:[@container_artifacts_(max-width:1247px)]:[&>.content-header]:h-auto pointer-fine:[@container_artifacts_(max-width:1247px)]:[&>.content-header]:py-[6px]',
  'pointer-fine:[@container_artifacts_(max-width:1247px)]:[&>.content-header]:gap-x-1 pointer-fine:[@container_artifacts_(max-width:1247px)]:[&>.content-header]:gap-y-[6px] pointer-fine:[@container_artifacts_(max-width:1247px)]:[&>.content-header>.page-actions]:contents pointer-fine:[@container_artifacts_(max-width:1247px)]:[&:not(.artifacts-browser)>.content-header>:is(.page-title,h1)]:flex-[1_1_0] pointer-coarse:[@container_artifacts_(max-width:1119px)]:[&>.content-header]:flex-wrap',
  'pointer-coarse:[@container_artifacts_(max-width:1119px)]:[&>.content-header]:h-auto pointer-coarse:[@container_artifacts_(max-width:1119px)]:[&>.content-header]:py-[6px] pointer-coarse:[@container_artifacts_(max-width:1119px)]:[&>.content-header]:gap-x-1 pointer-coarse:[@container_artifacts_(max-width:1119px)]:[&>.content-header]:gap-y-[6px] pointer-coarse:[@container_artifacts_(max-width:1119px)]:[&>.content-header>.page-actions]:contents',
  'pointer-coarse:[@container_artifacts_(max-width:1119px)]:[&:not(.artifacts-browser)>.content-header>:is(.page-title,h1)]:flex-[1_1_0]',
  'pointer-fine:min-[701px]:[@container_artifacts_(max-width:1247px)]:[&.artifacts-browser>.content-header>:is(.page-title,h1)]:flex-[1_1_0]',
  'pointer-coarse:min-[701px]:[@container_artifacts_(max-width:1119px)]:[&.artifacts-browser>.content-header>:is(.page-title,h1)]:flex-[1_1_0]',
].join(' ')
export const artifactBrowser = 'artifacts-browser [--browser-w:clamp(360px,33cqi,440px)] [@media(max-width:700px)]:[&>.content-header>:is(.page-title,h1)]:flex-[1_1_100%] [@media(max-width:700px)]:[&_:is(.panel-bar_.button,.list-column_.row>:is(a,button))]:min-h-[44px] [@media(max-width:700px)]:[&_.panel-bar]:h-auto [@media(max-width:700px)]:[&_.panel-bar]:min-h-[52px]'
export const artifactWorkspace = [
  'artifact-workspace flex flex-1 min-h-0 [&>.list-detail]:grid-rows-[minmax(0,1fr)]',
  'min-[701px]:[&>.list-detail:not(.open):not(:only-child)]:flex-[0_0_var(--browser-w)] min-[701px]:[&>.list-detail.open]:grid-cols-[var(--browser-w)_minmax(0,1fr)] min-[701px]:[&>.list-detail.open>.list-column]:[grid-area:1/1] min-[701px]:[&>.list-detail.open>.list-column]:p-0 min-[701px]:[&>.list-detail.open>.detail-panel]:[grid-area:1/2]',
  'min-[701px]:[&>.list-detail.open>.detail-panel]:w-full min-[701px]:[&>.list-detail.open>.detail-panel]:h-full min-[701px]:[&>.list-detail.open>.detail-panel]:overflow-auto min-[701px]:[&>.list-detail.open>.detail-panel]:shadow-none min-[701px]:[&>.list-detail.open>.detail-panel]:border-l',
  'min-[701px]:[&>.list-detail.open>.detail-panel]:border-line-soft min-[701px]:[&_.resize-handle]:hidden',
].join(' ')
export const artifactStatus = 'artifact-status m-0 px-[var(--spacing-gutter)] py-[8px]'
export const artifactKind = 'cell kind font-mono text-2xs text-muted w-[4.5rem] [@media(max-width:700px)]:hidden [@container(max-width:600px)]:hidden'

// Quiet, collapsed curl help for sending files from another machine. `copy` is the command as plain text.
export function Curl({ copy, children }: { copy: string; children: ReactNode }) {
  return (
    <details className="curl mt-[12px] text-muted text-(length:--text-2xs) [&:not([open])>:not(summary)]:hidden">
      <summary className="w-fit cursor-pointer pointer-coarse:py-[calc((var(--spacing-target-coarse)-1lh)/2)]">use curl</summary>
      <CurlRecipe copy={copy}>{children}</CurlRecipe>
    </details>
  )
}

const count = (n: number, one: string, many: string) => `${n.toLocaleString('en-US')} ${n === 1 ? one : many}`

// The folders that hold a search-everywhere result (file or folder), top first.
const where = (item: { folder_path?: Crumb[] }) => item.folder_path?.map(({ name }) => name).join(' / ') || 'artifacts'

const day = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric' })
const dayYear = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', year: 'numeric' })
const clock = new Intl.DateTimeFormat(undefined, { hour: 'numeric', minute: '2-digit' })
// A short time for a list cell: the clock today, else the day; the full time is on hover.
export function When({ iso }: { iso: string }) {
  const at = new Date(iso)
  const now = new Date()
  const text = at.toDateString() === now.toDateString() ? clock.format(at) : at.getFullYear() === now.getFullYear() ? day.format(at) : dayYear.format(at)
  return <time className="cell wrap-anywhere text-end text-(length:--text-2xs) text-muted time [@container(max-width:300px)]:hidden w-[5.5rem] [@media(max-width:700px)]:w-auto [@media(max-width:700px)]:pl-2" dateTime={iso} title={new Intl.DateTimeFormat(undefined, { dateStyle: 'full', timeStyle: 'short' }).format(at)}>{text}</time>
}

// Keep the current label's room first. Fold parents as a group when their full labels won't fit.
export function Crumbs({ path, current }: { path: Crumb[]; current?: ReactNode }) {
  return <span className="crumbs -ml-[6px] flex min-w-0 max-w-full flex-1 flex-wrap items-center gap-[2px] font-mono text-xs wrap-anywhere [.page-title_&]:flex-[0_1_auto] [&_:is(a,[aria-current])]:px-[6px] [&_:is(a,[aria-current])]:py-[2px] [&_a]:inline-flex [&_a]:items-center [&_a]:min-h-target-pointer pointer-coarse:[&_a]:min-h-target-coarse [&_a]:text-muted [&_a]:no-underline [&_a]:hover:bg-hover [&_a]:hover:text-fg [&_a]:focus-visible:-outline-offset-2 [&_[aria-current]]:text-fg">
    <Link to="/artifacts" aria-current={!path.length && !current ? 'page' : undefined}>artifacts</Link>
    {path.map((crumb, i) => <span key={crumb.id} className="crumb flex min-w-0 max-w-full items-center gap-[2px] [&>.glyph]:size-[12px] [&>.glyph]:shrink-0 [&>.glyph]:text-muted">
      <Glyph name="chevron" />
      <Link className="min-w-0" to={folderUrl(crumb.id)} aria-current={!current && i === path.length - 1 ? 'page' : undefined}><bdi>{crumb.name}</bdi></Link>
    </span>)}
    {current && <span className="crumb current flex min-w-0 max-w-full items-center gap-[2px] [&>.glyph]:size-[12px] [&>.glyph]:shrink-0 [&>.glyph]:text-muted">
      <Glyph name="chevron" /><span className="min-w-0" aria-current="page">{current}</span>
    </span>}
  </span>
}

export function ArtifactRouteError({ message, retry }: { message: string; retry?: () => void }) {
  return <main className="artifacts mx-auto box-border w-full max-w-data px-gutter pt-6 max-[700px]:pt-3">
    <title>artifacts · neenmachine</title>
    <PageHeader title="Artifacts" description="Browse files and folders." />
    <Note role="alert" tone="danger" label="File or folder unavailable"><p>{message}</p></Note>
    <div className="flex flex-wrap gap-2">
      {retry && <Button onClick={retry}>retry</Button>}
      <Link data-primitive="" data-ui="button" className={`${buttonStyle} button min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse`} to="/artifacts">back to artifacts</Link>
    </div>
  </main>
}

export function Component() {
  const params = useUrlParams()
  return params.get('view') === 'trash' ? <Trash /> : <Browser />
}

// Bounded safety limit for holding an active folder row while a debounced search commits mid-tap.
const folderHoldLimitMs = 1500

type BrowserFocusIntent =
  | { kind: 'row'; rowId: string }
  | { kind: 'handoff'; rowId: string | null; fallback: 'results'; folder: string }

type FolderHold = {
  folderId: string
  originFolder: string
  mode: 'columns' | 'list'
  columns: { listing: Listing; items: Artifact[] } | null
  rows: Row[]
  pointerId: number
}

function Browser() {
  const client = useQueryClient()
  const prefetchItem = useCallback((id: string) => {
    if (!id.startsWith('folder-')) return client.prefetchQuery(artifactQuery(client, id))
  }, [client])
  const moveFile = useMoveFile()
  const params = useUrlParams()
  const navigate = useNavigate()
  const { state } = useLocation()
  const folder = params.get('folder') ?? ''
  const q = params.get('q') ?? ''
  // The top level holds few files, so a search there looks everywhere unless the user picked the top level.
  const defaultEverywhere = !folder
  const everywhere = (params.get('everywhere') ?? (defaultEverywhere ? '1' : '0')) === '1'
  const browser = useArtifactBrowser(folder, q, everywhere, params.get('id'))
  const { listing, items, online } = browser
  const data = { folder, q, everywhere: !!q && everywhere, listing }
  const total = listing?.total ?? 0
  // The selected row may not be in the new results.
  const [query, setQuery] = useUrlSearch({ drop: ['id'] })
  const pendingSearch = query !== q
  usePrefetchTextWorker()
  const [selecting, selectMode] = useState(false)
  const [selection, setSelection] = useState<Map<string, Row>>(new Map())
  const [batch, setBatch] = useState<Row[]>()
  const [batchMoving, setBatchMoving] = useState(false)
  const selected = params.get('id')
  const finder = useFinderColumns(q)
  // The shown folder's path, also while a folder opened from a Finder column loads: that column names its path.
  const shown: Crumb[] | undefined = listing?.path ?? (finder && browser.pending ? state?.finderPath : undefined)
  const path = shown ?? []
  const current = path.at(-1)
  // While the next folder loads, columns keep the last folder listing; unmounting them would drop focus and scroll.
  // Only a folder listing is kept: search results are not a column's rows.
  const shownColumns = useRef<{ listing: Listing; items: Artifact[] }>(null)
  if (listing && finder) shownColumns.current = { listing, items }
  const columns = listing ? { listing, items } : shown && shownColumns.current
  const showColumns = finder && !selecting && !!columns
  // While organizing, Escape in search clears the selection before it clears the query.
  const organizeEscape = () => {
    if (!selecting || !selection.size) return false
    setSelection(new Map())
    return true
  }
  const [publishFolder, setPublishFolder] = useState<Crumb>()
  const [folderCommand, setFolderCommand] = useState<FolderCommand | null>(null)
  const change = useArtifactChange()
  const mounted = useRef(true)
  useEffect(() => {
    mounted.current = true
    const pending = takePendingRenameReopen(client)
    if (pending) setFolderCommand({ folder: currentFolder(client, pending), mode: 'rename' })
    return () => { mounted.current = false }
  }, [client])
  const reopenRename = (target: Crumb) => {
    if (mounted.current) setFolderCommand({ folder: currentFolder(client, target), mode: 'rename' })
    else {
      requestRenameReopen(client, target)
      void navigate(folderUrl(target.id))
    }
  }
  const focusIntent = useRef<BrowserFocusIntent | null>({ kind: 'row', rowId: params.get('id') ?? '' })
  const previousFolder = useRef(folder)
  if (previousFolder.current !== folder) {
    previousFolder.current = folder
    focusIntent.current = { kind: 'row', rowId: state?.artifactRow ?? params.get('id') ?? '' }
  }
  const rememberFocus = useCallback((intent: FinderFocusIntent) => {
    if (intent.passive && focusIntent.current?.kind === 'handoff' && focusIntent.current.folder === folder) return
    focusIntent.current = { kind: 'handoff', rowId: intent.rowId, fallback: intent.fallback, folder }
  }, [folder])
  const [folderHold, setFolderHold] = useState<FolderHold | null>(null)
  const activeHold = folderHold && folderHold.originFolder === folder && !selecting ? folderHold : null
  if (folderHold && !activeHold) setFolderHold(null)
  const effectiveShowColumns = activeHold ? activeHold.mode === 'columns' : showColumns
  const effectiveColumns = activeHold?.mode === 'columns' ? (activeHold.columns ?? columns) : columns
  const effectivePath = activeHold?.mode === 'columns' ? (activeHold.columns?.listing.path ?? path) : path
  useEffect(() => {
    if (!folderHold) return
    let releaseTimer: ReturnType<typeof setTimeout> | undefined
    const clear = () => {
      if (releaseTimer !== undefined) clearTimeout(releaseTimer)
      setFolderHold(null)
    }
    const safetyTimer = setTimeout(clear, folderHoldLimitMs)
    const onClick = () => {
      if (releaseTimer !== undefined) clearTimeout(releaseTimer)
      queueMicrotask(clear)
    }
    const onPointerUp = (event: PointerEvent) => {
      if (event.pointerId !== folderHold.pointerId) return
      if (releaseTimer !== undefined) clearTimeout(releaseTimer)
      releaseTimer = setTimeout(clear, 80)
    }
    const onPointerCancel = (event: PointerEvent) => {
      if (event.pointerId === folderHold.pointerId) clear()
    }
    window.addEventListener('click', onClick, false)
    window.addEventListener('pointerup', onPointerUp, true)
    window.addEventListener('pointercancel', onPointerCancel, true)
    window.addEventListener('lostpointercapture', clear, true)
    window.addEventListener('blur', clear)
    return () => {
      clearTimeout(safetyTimer)
      if (releaseTimer !== undefined) clearTimeout(releaseTimer)
      window.removeEventListener('click', onClick, false)
      window.removeEventListener('pointerup', onPointerUp, true)
      window.removeEventListener('pointercancel', onPointerCancel, true)
      window.removeEventListener('lostpointercapture', clear, true)
      window.removeEventListener('blur', clear)
    }
  }, [folderHold])
  const { rows: uploads, owner } = useArtifactUploads()
  const limits = useQuery(uploadLimits())
  const canUpload = online && !!limits.data && !!listing
  const [dragging, setDragging] = useState(false)
  const picker = useRef<HTMLInputElement>(null)
  const upload = (files: File[]) => { if (canUpload) owner.add(files, folder, limits.data!.max_bytes) }
  // Leaving a trashed folder goes to its parent; a trashed row hands its selection to the next row.
  const trashFolder = (target: Crumb) => void moveToTrash(client, 'folder', target, (url) => void navigate(url), () => {
    const index = path.findIndex(({ id }) => id === target.id)
    if (index >= 0) void navigate(folderUrl(path[index - 1]?.id), { replace: true })
    else if (selected === `folder-${target.id}`) removed(selected)
  }).catch(() => {})
  const trashFile = (file: Artifact) => void moveToTrash(client, 'file', file, (url) => void navigate(url), () => removed(file.id)).catch(() => {})
  const onFolderCommand = (command: FolderCommand) => command.mode === 'trash' ? trashFolder(command.folder) : setFolderCommand(command)

  const resolveHandoffTarget = (): HTMLElement | null => {
    const intent = focusIntent.current
    if (!intent || intent.kind !== 'handoff') {
      return document.querySelector<HTMLElement>('.list-column [tabindex="0"], .list-column')
    }
    if (intent.rowId) {
      const exact = document.querySelector<HTMLElement>(`.list-column a[data-id="${CSS.escape(intent.rowId)}"]`)
      if (exact) {
        focusIntent.current = null
        return exact
      }
    }
    if (browser.pending && !listing) {
      return document.querySelector<HTMLElement>('.list-column')
    }
    focusIntent.current = null
    return document.querySelector<HTMLElement>('.list-column [tabindex="0"], .list-column')
  }

  useLayoutEffect(() => {
    const intent = focusIntent.current
    if (!intent) return
    if (intent.kind === 'handoff') {
      if (effectiveShowColumns) {
        if (!pendingSearch && !q) focusIntent.current = null
        return
      }
      if (holdsFocus()) return
      const active = document.activeElement
      if (active && active !== document.body && !active.closest('.list-column, .detail-panel')) {
        focusIntent.current = null
        return
      }
      const target = resolveHandoffTarget()
      if (!target) return
      target.focus({ preventScroll: true })
      if (target.matches('a[data-id]')) target.scrollIntoView({ block: 'nearest' })
      return
    }
    const row = document.querySelector<HTMLElement>(intent.rowId ? `.list-column a[data-id="${CSS.escape(intent.rowId)}"]` : '.list-column')
    if (!row) return
    // Not on a fresh page load (a deep link: no ring before the user did anything), nor when the user has moved on to
    // another control; the panel's controls were replaced with the row's next file. Browsers without userActivation
    // (Safari < 16.4, Firefox < 120) focus as before. A row still hidden behind a phone's open panel waits for it to
    // close; a closing panel may hand focus to its own row, which is the row that just left.
    if (navigator.userActivation?.hasBeenActive !== false && (document.activeElement === document.body || document.activeElement?.closest('.detail-panel, .list-column'))) {
      row.focus()
      if (document.activeElement !== row) return
    }
    focusIntent.current = null
  })

  // The page owns going up a folder, including when focus is in the preview.
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      const cmdUp = effectiveShowColumns && shortcuts['finder columns'].parent.keys.includes(event.key) && event.metaKey
      if (!cmdUp && (effectiveShowColumns || !shortcuts.artifacts.up.keys.includes(event.key))) return
      if (!data.folder || ignoreHotkey(event, cmdUp)) return
      if (cmdUp && (event.shiftKey || event.isComposing || event.keyCode === 229)) return
      // A view transition can change the URL before this page's listener unmounts.
      if (cmdUp && !matchPath('/artifacts', window.location.pathname)) return
      event.preventDefault()
      // The parent folder's own view: what `folderUrl` would open, so a search typed here is flushed to the left entry.
      void navigate(folderUrl(path.at(-2)?.id), { state: cmdUp ? undefined : { artifactRow: `folder-${folder}` }, preventScrollReset: true })
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  })

  // Files dropped anywhere on the page upload; the browser must not open them instead.
  useEffect(() => {
    const hasFiles = (event: DragEvent) => event.dataTransfer?.types.includes('Files') ?? false
    const over = (event: DragEvent) => {
      if (!hasFiles(event)) return
      event.preventDefault()
      if (canUpload) setDragging(true)
    }
    const leave = (event: DragEvent) => {
      if (event.relatedTarget === null) setDragging(false)
    }
    const drop = (event: DragEvent) => {
      if (!hasFiles(event)) return
      event.preventDefault()
      setDragging(false)
      void upload([...event.dataTransfer!.files])
    }
    window.addEventListener('dragover', over)
    window.addEventListener('dragleave', leave)
    window.addEventListener('drop', drop)
    return () => {
      window.removeEventListener('dragover', over)
      window.removeEventListener('dragleave', leave)
      window.removeEventListener('drop', drop)
    }
  })

  const rows = [
    ...browser.folders.map(folderRow),
    ...items.map(fileRow),
  ]
  const effectiveRows = activeHold?.mode === 'list' ? activeHold.rows : rows
  const onFolderPointerDownCapture = (event: ReactPointerEvent<HTMLElement>) => {
    if (!pendingSearch || selecting || !event.isPrimary || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
    const target = event.target as Element
    const folderId = effectiveShowColumns
      ? target.closest<HTMLElement>('.finder-row[data-folder-id]')?.dataset.folderId
      : target.closest<HTMLElement>('.list-column a[data-id^="folder-"]')?.dataset.id?.slice('folder-'.length)
    if (!folderId) return
    setFolderHold({
      folderId,
      originFolder: folder,
      mode: effectiveShowColumns ? 'columns' : 'list',
      columns: effectiveColumns ? { listing: effectiveColumns.listing, items: effectiveColumns.items } : null,
      rows: effectiveRows,
      pointerId: event.pointerId,
    })
  }

  // A trashed row leaves the list; the selection moves to the next row, or the previous at the end.
  // A phone shows one file at a time: it goes back to the list with focus on that row instead of opening it.
  function removed(id: string) {
    const index = rows.findIndex((row) => row.id === id)
    const next = rows[index + 1] ?? rows[index - 1]
    focusIntent.current = { kind: 'row', rowId: index >= 0 && next ? next.id : '' }
    const open = window.matchMedia(phone).matches ? null : next
    void setUrlParams({ id: index >= 0 && open ? open.id : null })
  }

  async function dragMove(file: Artifact, target: Folder) {
    const run = () => moveFile(file, target.id, target.name, [...path.slice(0, path.findIndex(({ id }) => id === target.parent_id) + 1), target])
    try { await run() } catch (error) {
      const retry = () => void dragMove(file, target)
      notice.error(failure(error), { id: `artifact:${file.id}:move`, action: { label: 'retry', run: retry } })
    }
  }

  // The selected row may not be in the new results; without a search, the folder's list does not change.
  const setEverywhere = (on: boolean) => void setUrlParams({ everywhere: on ? '1' : '0', ...(params.has('q') && { id: null }) })

  const folderCount = q ? listing?.folder_total ?? 0 : browser.folders.length
  const uploadUrl = `${window.location.origin}${api}/files${data.folder ? `?folder=${encodeURIComponent(folder)}` : ''}`
  const hasUploads = uploads.some((upload) => upload.folder === folder)
  const moreRows = <>
    {browser.error && online && <Note className="mx-gutter" tone="danger" label="Files unavailable" role="alert"><p>{listing ? 'some files could not load.' : failure(browser.error)}</p><Button onClick={browser.retry}>retry</Button></Note>}
    {browser.pending && online && <p className="list-note m-0 px-gutter py-3" role="status">loading files…</p>}
    {browser.loadingMore && online && <p className="list-note m-0 px-gutter py-3" role="status">loading more files…</p>}
    <div ref={browser.edge} className="artifact-page-edge h-px [@media(max-width:700px)]:[main[data-detail]_&]:hidden" aria-hidden="true" />
  </>
  // The keys that act in the open column. → and enter act only on a current folder row, space on a current file row:
  // the only current row with the overview shown is the ringed file (`ringed`), so a fresh column names ↑, ↓ and ←.
  const hints = (ringed: boolean) => effectiveShowColumns
    ? [...folderCount + items.length ? ['↑ and ↓ to browse'] : [], ...current ? ['← for the parent column'] : [], ...ringed ? ['space for a full preview'] : []]
    : ['↑ and ↓ to browse', 'enter to open']
  const overview = (ringed = false) => <aside className="artifact-overview flex-1 min-w-0 overflow-auto px-7 py-6 border-l border-line-soft [.finder-main>&]:border-l-0 [@media(max-width:700px)]:hidden" aria-label="folder overview">
    <h2 className="m-0 text-lg wrap-anywhere">{current?.name ?? 'artifacts'}</h2>
    <p className="mt-2 mb-0 font-mono text-2xs">{q
      ? `${count(folderCount, 'folder match', 'folder matches')} · ${count(total, 'file match', 'file matches')}`
      : `${count(folderCount, 'folder', 'folders')} · ${count(total, 'file', 'files')}`}</p>
    {!q && <p className="mt-1 mb-0 font-mono text-2xs text-muted">{size(items.reduce((bytes, file) => bytes + file.size, 0))} in {items.length === total ? 'this folder' : 'loaded files'}</p>}
    {!q && items.length > 0 && <><h3 className="mt-7 mb-2 font-mono text-2xs text-muted">recent uploads</h3><ul className="m-0 p-0 list-none">{items.slice(0, 3).map((file) => <li key={file.id} className="wrap-anywhere odd:bg-stripe">
      <Link className="flex box-border min-h-target-pointer items-center px-3 py-1.5 font-mono text-md/[1.35] text-fg no-underline hover:bg-hover pointer-coarse:min-h-target-coarse focus-visible:-outline-offset-2" to={selectIn(folder, file.id)}>{file.name}</Link></li>)}</ul></>}
    {/* The keys that work in the view on screen: Finder columns rename with enter, as in macOS Finder; the list opens
        with it. A touch screen has no keys to name. */}
    {!matchMedia('(hover: none)').matches && hints(ringed).length > 0 && <p className="mt-6 mb-0 font-mono text-2xs text-muted">open a folder or file with one click. use {new Intl.ListFormat('en').format(hints(ringed))}.</p>}
  </aside>
  if (listing === null) return <ArtifactRouteError message="this folder does not exist. it was deleted, or the link is wrong." />

  return (
    <main onPointerDownCapture={onFolderPointerDownCapture} className={`artifacts mx-auto box-border flex h-full w-full max-w-data flex-col px-[48px] pt-6 max-[1172px]:px-5 max-[700px]:pt-3 [container:artifacts/inline-size] [&_.list-detail]:flex-1 [&_.list-detail]:min-h-0 [&_.list-column]:h-full [&_.list-column]:overflow-auto [&_.event-kind_.glyph]:text-muted [&_.form-error:not(:empty)]:mt-2 ${artifactBrowser} [@media(max-width:700px)]:data-detail:[&>:not(.artifact-workspace)]:invisible [@media(max-width:700px)]:data-detail:[&_.list-column]:invisible`} data-detail={!!selected || undefined}>
      <title>{`${current ? current.name : 'artifacts'} · neenmachine`}</title>
      <PageHeader title="Artifacts" description="Browse files and folders." action={
        <Button className="primary artifact-upload max-[700px]:min-h-target-coarse max-[700px]:px-2.5 max-[700px]:text-(length:--text-2xs) [@media(max-width:359px)]:w-[var(--spacing-control)] [@media(max-width:359px)]:p-0 [@media(max-width:359px)]:[&>.label]:hidden" disabled={!canUpload} aria-label="upload" title="upload" onClick={() => picker.current?.click()}>
          <Glyph name="upload" /><span className="label">upload</span>
        </Button>
      } />
      <nav aria-label="artifact controls" className="artifact-toolbar mt-2 [@media(max-width:700px)]:mt-1 mb-2 flex min-h-[50px] shrink-0 flex-wrap items-center gap-x-1 gap-y-1 bg-toolbar px-3 py-1 max-[700px]:[&_:is(button,input)]:min-h-target-coarse max-[700px]:[&_button]:min-w-target-coarse [&_.crumbs_a]:inline-flex [&_.crumbs_a]:min-h-target-pointer [&_.crumbs_a]:items-center max-[700px]:[&_.crumbs_a]:min-h-target-coarse">
        <div className="flex min-w-0 flex-[1_1_14rem] items-center gap-2 max-[700px]:basis-full">
          {current && <Link data-primitive="" data-ui="button" className={`${buttonStyle} button artifact-parent hidden [@media(max-width:700px)]:inline-flex [@media(max-width:700px)]:min-h-[44px] min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse`} to={folderUrl(path.at(-2)?.id)} state={{ artifactRow: `folder-${current.id}` }} aria-label={`back to ${path.at(-2)?.name ?? 'artifacts'}`}>← back</Link>}
          <Crumbs path={path} />
          {current && (
            // The key resets the menu when the folder changes: it must not stay open, mid-confirm, on the parent.
            <Menu key={current.id} label={`${current.name} folder actions`} trigger={<IconButton aria-label={`${current.name} folder actions`} title={`${current.name} folder actions`}><Glyph name="more" /></IconButton>}>
              <button type="button" disabled={!online} onClick={() => setPublishFolder(current)}>publish folder</button>
              {folderButtons((mode) => onFolderCommand({ folder: current, mode, source: 'menu' }), !online)}
            </Menu>
          )}
        </div>
        <FilterDisclosure label="filter artifacts" activeCount={Number(!!query) + Number(everywhere !== defaultEverywhere)}
          search={{ value: query, onChange: setQuery, label: everywhere ? 'search all files and folders' : current ? 'search in this folder' : 'search top level',
            placeholder: everywhere ? 'search everywhere' : 'search files and folders', onEscape: organizeEscape }}
          resultTarget={() => document.querySelector<HTMLElement>('.list-column [tabindex="0"], .finder-rows[data-current]:has([role="option"])')}>
          <fieldset className="m-0 flex flex-wrap border-0 p-0">
            <legend className="sr-only">search in</legend>
            {[false, true].map(all => <label key={String(all)} className="relative flex min-h-(--spacing-row) cursor-pointer items-center px-2 font-mono text-(length:--text-xs) text-muted has-checked:text-fg has-checked:underline has-[:focus-visible]:outline-2 has-[:focus-visible]:outline-fg -outline-offset-2 forced-colors:has-[:focus-visible]:outline-[Highlight]">
              <input className="absolute inset-0 m-0 size-full cursor-inherit opacity-0" type="radio" name="artifact-scope" checked={everywhere === all} onChange={() => setEverywhere(all)} />
              {all ? 'everywhere' : current ? 'this folder' : 'top level'}
            </label>)}
          </fieldset>
        </FilterDisclosure>
        <Popover label="upload with curl" initialFocusId="copy-upload-command" trigger={<IconButton className="[@media(max-width:700px)]:min-h-target-coarse [@media(max-width:700px)]:min-w-target-coarse" aria-label="upload with curl" title="upload with curl"><Glyph name="terminal" /></IconButton>}>
          {() => <div className="curl-help [&>.button.copy]:mt-1">
            <p>upload into {current ? <strong>{current.name}</strong> : 'artifacts'} from another machine:</p>
            <CurlRecipe copyId="copy-upload-command" copy={`curl -F file=@path ${shellQuote(uploadUrl)}`}>curl -F file=@<var>path</var> {shellQuote(uploadUrl)}</CurlRecipe>
          </div>}
        </Popover>
        <Popover key={data.folder} label="new folder" initialFocusId="new-folder-name" trigger={<Button className="ghost [@container_artifacts_(max-width:999px)]:w-[var(--spacing-control)] [@container_artifacts_(max-width:999px)]:p-0 [@container_artifacts_(max-width:999px)]:[&>.label]:hidden pointer-coarse:[@container_artifacts_(max-width:1247px)]:w-[var(--spacing-control)] pointer-coarse:[@container_artifacts_(max-width:1247px)]:p-0 pointer-coarse:[@container_artifacts_(max-width:1247px)]:[&>.label]:hidden" title="new folder"><Glyph name="folder-plus" /><span className="label">new folder</span></Button>}>
          {(close) => <NewFolder disabled={!online || !shown} parent={data.folder} onCreated={(folder) => {
            // Focus goes to the new row (the list, or the folder's Finder column, until the row renders), not back to
            // this button; an active search may not include the new folder, so focus stays on the button.
            if (q) return close()
            focusIntent.current = { kind: 'row', rowId: `folder-${folder.id}` }
            close(() => document.querySelector<HTMLElement>(`.list-column a[data-id="folder-${folder.id}"]`)
              ?? document.querySelector<HTMLElement>('.list-column, .finder-rows[data-current]'))
            // A Finder column shows its focused row as the selected one; the entry keeps its `state`, the path of a folder still loading.
            if (effectiveShowColumns) void setUrlParams({ id: `folder-${folder.id}` })
          }} />}
        </Popover>
        <Button className="ghost [@media(max-width:700px)]:min-h-target-coarse" aria-pressed={selecting} disabled={!listing && !selecting} onClick={() => {
          if (selecting) setSelection(new Map())
          else if (selected) void setUrlParams({ id: null })
          selectMode(!selecting)
        }}>{selecting ? 'done' : 'organize'}</Button>
        <input ref={picker} type="file" multiple hidden onChange={(event) => {
          void upload([...(event.target.files ?? [])])
          event.target.value = ''
        }} />
        {!current && <Link data-primitive="" data-ui="button" className={`${buttonStyle} button ghost artifact-trash ml-auto flex-none [@media(max-width:700px)]:w-11 [@media(max-width:700px)]:p-0 [@media(max-width:700px)]:[&>.label]:hidden min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse max-[700px]:min-h-target-coarse max-[700px]:min-w-target-coarse`} to={trashUrl} aria-label="trash" title="trash"><Glyph name="trash" /><span className="label">trash</span></Link>}
      </nav>
      {!online && <p className={artifactStatus} role="status">offline · changes are unavailable.</p>}
      {limits.isError && online && <p className={artifactStatus} role="status">upload unavailable. <Button onClick={() => void limits.refetch()}>retry upload setup</Button></p>}

      {hasUploads && <ul className="uploads flex-none max-h-[30%] overflow-auto grid gap-[4px] m-0 py-[4px] px-[var(--spacing-gutter)] list-none" aria-label="uploads to this folder">
        {uploads.filter((upload) => upload.folder === folder).map(({ id, file, state, progress, message }) => <li key={id} className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 px-2 text-(length:--text-xs) odd:bg-stripe">
          <span className="upload-name min-w-0 flex-1 wrap-anywhere">{file.name}</span>
          {(state === 'queued' || state === 'sending') && <progress className="flex-[0_1_8rem] min-w-0 h-[.6rem] accent-positive bg-selected [&::-webkit-progress-bar]:bg-selected [&::-webkit-progress-value]:bg-positive [&::-moz-progress-bar]:bg-positive" max={1} value={state === 'queued' ? 0 : progress} aria-label={`${file.name} upload`} />}
          <StatusBadge tone={state === 'refused' ? 'bad' : 'neutral'} role="status">{message ?? (state === 'queued' ? 'queued' : progress === undefined ? 'uploading…' : `${Math.floor(progress * 100)}%`)}</StatusBadge>
          {state === 'refused' && <Button disabled={!online} onClick={() => owner.retry(id)}>retry</Button>}
          <Button className="ghost" onClick={() => owner.cancel(id)}>{state === 'queued' ? 'cancel' : state === 'sending' ? 'stop transfer' : 'dismiss'}</Button>
        </li>)}
      </ul>}

      {effectiveShowColumns && effectiveColumns ? (
        <Columns listing={effectiveColumns.listing} path={effectivePath} folder={folder} selected={selected} items={effectiveColumns.items} more={listing && moreRows} overview={effectiveColumns.listing ? overview : null} online={online}
          pendingSearch={pendingSearch} onFocusIntent={rememberFocus}
          onFolderCommand={onFolderCommand} onFileTrash={trashFile} onMove={dragMove}
          preview={selected && !selected.startsWith('folder-') && (
            <Panel key={selected} id={selected} item={items.find(({ id }) => id === selected)}
              onTrashed={() => removed(selected)} onGone={() => void refreshListings(client)} />
          )} />
      ) : <div className={`${artifactWorkspace} [&_.list-column]:[--group-label-height:44px] [&_.rows>.row]:grid-cols-[minmax(0,1fr)] [&_.rows>.row:nth-child(odd):not([data-current],[data-picked])]:bg-stripe [@media(hover:hover)_and_(pointer:fine)]:[&_.rows>.row:not([data-current],[data-picked]):hover]:bg-hover [&_.rows>.row>[data-id]]:min-h-[47px] [&_.rows>.row>[data-id]]:min-w-0 [&_.rows>.row>[data-id]]:py-2 max-[700px]:[&_.rows>.row]:grid-flow-row max-[700px]:[&_.rows>.row]:grid-cols-[minmax(0,1fr)_auto] max-[700px]:[&_.rows>.row>[data-id]]:col-span-full max-[700px]:[&_.rows>.row>.cell.size]:pl-gutter max-[700px]:[&_.rows>.row>.cell.size]:text-start max-[700px]:[&_.rows>.row>.cell.time]:col-start-2 max-[700px]:[&_.rows>.row>.cell.time]:pb-2 max-[700px]:[&_.rows>.row>.cell.size]:pb-2`}>
        <ListDetail
          items={effectiveRows} backLabel="back to files"
          {...(selecting ? { selectionMode: 'multiple' as const, selectedIds: new Set(selection.keys()), onSelectedIdsChange: (ids: ReadonlySet<string>) => {
            const known = new Map([...selection, ...rows.map((row) => [row.id, row] as const)])
            setSelection(new Map([...ids].flatMap((id) => known.has(id) ? [[id, known.get(id)!]] : [])))
          }, bulkActions: () => <Button disabled={!online} onClick={() => setBatch([...selection.values()])}>move selected</Button> } : { selectionMode: 'single' as const })}
          prefetchItem={prefetchItem}
          group={(row) => (row.folder ? 'folders' : data.q ? (data.everywhere ? 'matches everywhere' : 'matches') : 'files')}
          renderGroupHeader={(name, rows) => <h2 className="group-label sticky top-0 z-[2] m-0 flex h-(--group-label-height) items-center gap-2 bg-toolbar px-4 font-mono text-sm font-semibold capitalize">{name} <span className="text-(length:--text-2xs) font-normal text-muted tabular-nums">{name === 'folders' && data.q ? folderCount : rows.length}</span></h2>}
          title={(row) => row.folder
            ? <><Glyph name="folder" /><span className="flex min-w-0 flex-1 flex-col"><span className="row-title min-w-0 wrap-anywhere font-mono text-md/[1.35]">{row.folder.name}</span>
              {data.everywhere && <span className="row-where wrap-anywhere hidden text-muted text-(length:--text-2xs) font-normal [@container(max-width:680px)]:block">{where(row.folder)}</span>}</span><Glyph name="chevron" /></>
            : <><Glyph name={row.file.kind} /><span className="flex min-w-0 flex-1 flex-col"><span className="row-title min-w-0 wrap-anywhere font-mono text-md/[1.35]">{row.file.name}</span>
              {/* Where a narrow list has no room for the "where" column, the folder goes under the name. */}
              {data.everywhere && <span className="row-where wrap-anywhere hidden text-muted text-(length:--text-2xs) font-normal [@container(max-width:680px)]:block">{where(row.file)}</span>}</span></>}
          meta={(row) => row.folder ? <>
            {data.everywhere && <span className="cell wrap-anywhere text-end font-mono text-2xs text-muted where w-[12rem] pr-[12px] text-right [@media(max-width:700px)]:hidden [@container(max-width:680px)]:hidden" title={where(row.folder)}>{where(row.folder)}</span>}
            <span className={`${artifactKind} invisible`} /><span className="cell wrap-anywhere text-end font-mono text-2xs text-muted size w-[5.5rem] [@media(max-width:700px)]:w-auto [@media(max-width:700px)]:empty:hidden" /><When iso={row.folder.created_at} />
          </> : <>
            {/* Cut from the start, so the nearest folder stays in view. */}
            {data.everywhere && <span className="cell wrap-anywhere text-end font-mono text-2xs text-muted where w-[12rem] pr-[12px] text-right [@media(max-width:700px)]:hidden [@container(max-width:680px)]:hidden" title={where(row.file)}>{where(row.file)}</span>}
            <span className={artifactKind}>{kindLabel(row.file)}</span>
            <span className="cell wrap-anywhere text-end font-mono text-2xs text-muted size w-[5.5rem] [@media(max-width:700px)]:w-auto [@media(max-width:700px)]:pl-2 [@media(max-width:700px)]:empty:hidden">{size(row.file.size)}</span>
            <When iso={row.file.created_at} />
          </>}
          href={(row) => (row.folder ? folderUrl(row.folder.id) : `/artifacts/${row.file.id}`)}
          link={(row) => (row.folder ? folderUrl(row.folder.id) : null)}
          panel={(id, row) => id.startsWith('folder-')
            ? row?.folder
              ? <><Link data-primitive="" data-ui="button" className={`${buttonStyle} button min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse`} to={folderUrl(row.folder.id)}>open {row.folder.name}</Link>
                <FolderCommands disabled={!online} onCommand={(mode) => onFolderCommand({ folder: row.folder!, mode })} /></>
              : <p className="text-muted">folder not found. it was deleted, or the link is wrong.</p>
            : <Panel key={id} id={id} item={row?.file} onTrashed={() => removed(id)} onGone={() => void refreshListings(client)} />}
        >
          {!effectiveRows.length && !!listing && !hasUploads && <div className="empty-state px-gutter py-4 text-muted [&_p]:m-0 [&_p]:mb-2.5">
            <p>{q ? 'no matches' : current ? 'this folder is empty' : 'no artifacts yet'}</p>
            {q ? <Button onClick={() => { void setUrlParams({ q: null, id: null }); focusList() }}>show all</Button>
              : <Button disabled={!canUpload} onClick={() => picker.current?.click()}>upload files</Button>}
          </div>}
          {moreRows}
        </ListDetail>
        {!selected && !selecting && overview()}
      </div>}

      {batch && <Dialog open title={`move ${batch.length} selected`} description="items move one at a time. unsuccessful moves stay selected." busy={batchMoving} onOpenChange={() => setBatch(undefined)}>
        {(cancel, complete) => <><FolderPicker start={folder} errorRow={false} run={async (at, name, crumbs) => {
          setBatchMoving(true)
          let failed = 0
          for (const row of batch) {
            try {
              if (row.file && (row.file.folder_id ?? '') !== at) await moveFile(row.file, at || null, name, crumbs, false)
              if (row.folder && (row.folder.parent_id ?? '') !== at) await artifactWrite(client, 'PATCH', `/folders/${encodeURIComponent(row.folder.id)}`, { parent_id: at || null })
              setSelection((prior) => { const next = new Map(prior); next.delete(row.id); return next })
            } catch { failed++ }
          }
          setBatchMoving(false)
          complete(() => { setBatch(undefined); notice[failed ? 'error' : 'success'](`${batch.length - failed} completed. ${failed ? `${failed} could not be confirmed; check their folders before retrying.` : ''}`) })
        }} />{cancel}</>}
      </Dialog>}

      {folderCommand && <RenameFolderDialog key={folderCommand.folder.id} folder={currentFolder(client, folderCommand.folder)}
        mutateAsync={change.mutateAsync} onReopen={reopenRename} onClose={() => setFolderCommand(null)}
        finalFocus={folderCommand.source === 'column' ? (opener) => {
          if (opener?.isConnected) return opener
          return resolveHandoffTarget() ?? false
        } : undefined} />}
      {publishFolder && <Publication command={{ action: 'publish', kind: 'folder', source: publishFolder }} onClose={() => setPublishFolder(undefined)} />}
      {dragging && <div className="drop-target fixed inset-[12px] z-20 grid place-items-center pointer-events-none border border-dashed border-fg rounded-control bg-[color-mix(in_srgb,var(--color-canvas)_88%,transparent)] text-fg text-(length:--text-base)" aria-hidden="true">drop to upload{current ? ` into ${current.name}` : ''}</div>}
    </main>
  )
}

// A new folder in the current one: a name field; the API's reason shows when it refuses the name.
function NewFolder({ parent, onCreated, disabled }: { parent: string; onCreated: (folder: Folder) => void; disabled: boolean }) {
  const client = useQueryClient()
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const input = useRef<HTMLTextAreaElement>(null)
  // Focus synchronously on mount so a first printable key typed immediately after opening lands in the field.
  useLayoutEffect(() => {
    input.current?.focus({ preventScroll: true })
  }, [])
  return (
    <form className="menu-form grid gap-[6px]" onSubmit={async (event) => {
      event.preventDefault()
      if (busy || disabled) return
      const name = new FormData(event.currentTarget).get('name') as string
      setBusy(true)
      setError('')
      try {
        onCreated(await artifactWrite(client, 'POST', '/folders', { name, parent_id: parent || null }))
      } catch (error) {
        setError(failure(error))
        setBusy(false)
      }
    }}>
      <label className="text-muted text-(length:--text-2xs)" htmlFor="new-folder-name">folder name</label>
      <NameInput ref={input} id="new-folder-name" invalid={!!error} describedBy="new-folder-error" />
      <p id="new-folder-error" className="form-error m-0 text-(length:--text-2xs) text-danger empty:hidden" role="alert">{error}</p>
      <Button type="submit" className="primary" busy={busy} disabled={disabled}>{busy ? 'creating…' : 'create folder'}</Button>
    </form>
  )
}

const nameLimit = 100

// A folder name field. The browser stops typing at the limit, so a note says why.
function NameInput({ ref, id, defaultValue, invalid, describedBy, label, readOnly }: { ref?: Ref<HTMLTextAreaElement>; id?: string; defaultValue?: string; invalid?: boolean; describedBy?: string; label?: string; readOnly?: boolean }) {
  const [length, setLength] = useState(defaultValue?.length ?? 0)
  return (
    <>
      <NameField ref={ref} id={id} name="name" aria-label={label} defaultValue={defaultValue} required maxLength={nameLimit} readOnly={readOnly}
        autoComplete="off" spellCheck={false} aria-invalid={invalid || undefined} aria-describedby={describedBy}
        onFocus={(event) => defaultValue && event.target.select()} onInput={(event) => setLength(event.currentTarget.value.length)} />
      {length >= nameLimit && <p className="text-muted name-limit [.artifacts_&]:m-0 [.artifacts_&]:text-(length:--text-2xs) [.artifacts_&]:basis-full" role="status">{nameLimit} characters is the limit.</p>}
    </>
  )
}

function RenameFolderDialog({ folder, mutateAsync, onReopen, onClose, finalFocus }: {
  folder: Crumb
  mutateAsync: ReturnType<typeof useArtifactChange>['mutateAsync']
  onReopen: (folder: Crumb) => void
  onClose: () => void
  finalFocus?: (opener: HTMLElement | null) => HTMLElement | false
}) {
  const client = useQueryClient()
  const [initialDraft] = useState(() => getRenameDraft(client, folder.id))
  const [error, setError] = useState(initialDraft?.error ?? '')
  const online = useArtifactsOnline()
  const renaming = useIsFolderRenaming(folder.id)
  const submitted = useRef(false)
  const accepted = useRef(false)
  const wasRenaming = useRef(renaming)
  useEffect(() => {
    if (wasRenaming.current && !renaming) {
      const refused = getRenameDraft(client, folder.id)?.error
      if (refused) setError(refused)
    }
    wasRenaming.current = renaming
  }, [client, folder.id, renaming])
  return <Dialog open title={`rename ${folder.name}`} busy={false} finalFocus={finalFocus} onOpenChange={() => {
    if (!accepted.current && !isFolderRenaming(client, folder.id)) clearRenameDraft(client, folder.id)
    onClose()
  }}>
    {(cancel, complete) => <form onInput={(event) => {
      setRenameDraft(client, folder.id, String(new FormData(event.currentTarget).get('name') ?? ''))
      if (error) setError('')
    }} onSubmit={(event) => {
      event.preventDefault()
      if (submitted.current || !online || renaming || isFolderRenaming(client, folder.id)) return
      const name = String(new FormData(event.currentTarget).get('name') ?? '')
      submitted.current = true
      setError('')
      let wasAccepted = false
      void renameFolder(client, folder, name, {
        mutateAsync,
        onAccepted: () => {
          wasAccepted = true
          accepted.current = true
          complete()
        },
        onReopen,
      }).catch(() => {})
      if (!wasAccepted) submitted.current = false
    }}>
      <NameInput label="folder name" defaultValue={initialDraft?.name ?? folder.name} invalid={!!error} describedBy={error ? 'rename-folder-error' : undefined} readOnly={renaming} />
      {error && <p id="rename-folder-error" className="form-error m-0 text-(length:--text-2xs) text-danger empty:hidden" role="alert">{error}</p>}
      <div className="actions flex flex-wrap items-center gap-1.5 dialog-actions mt-2.5">
        {cancel}
        <Button type="submit" className="primary" failed={!!error} disabled={!online || renaming}>save</Button>
      </div>
    </form>}
  </Dialog>
}

// A folder's commands: the same buttons in the folder actions menu and in a folder row's panel.
function folderButtons(onCommand: (mode: FolderCommand['mode']) => void, disabled: boolean, className?: string) {
  return [
    <button key="rename" type="button" className={className} aria-haspopup="dialog" disabled={disabled} onClick={() => onCommand('rename')}>rename</button>,
    <button key="trash" type="button" className={className} disabled={disabled} onClick={() => onCommand('trash')}>move to trash</button>,
  ]
}

function FolderCommands({ onCommand, disabled }: { disabled: boolean; onCommand: (mode: FolderCommand['mode']) => void }) {
  return <div className="folder-actions mt-[12px]"><div className="actions flex flex-wrap items-center gap-1.5">{folderButtons(onCommand, disabled, 'button [@media(max-width:700px)]:[.artifact-actions+.folder-actions_&]:min-h-[var(--spacing-target-coarse)]')}</div></div>
}

// The selected file: from the loaded rows, else fetched by id (a reload on a later page, or a shared link).
// A listed file found deleted (in another tab, with curl) refreshes the list and keeps its name and kind on show.
function Panel({ id, item, onTrashed, onGone }: {
  id: string; item?: Artifact; onTrashed: () => void; onGone: () => void
}) {
  const query = useQuery(artifactQuery(useQueryClient(), id))
  const artifact = query.data === null ? 'missing' : query.data ?? item ?? (query.isError ? { error: failure(query.error) } : undefined)
  const [seen, setSeen] = useState(item)
  if (item && item !== seen) setSeen(item)
  const gone = artifact === 'missing' && item !== undefined
  const refresh = useEffectEvent(onGone)
  useEffect(() => { if (gone) refresh() }, [gone])
  if (!artifact) return <><span className="sr-only" role="status">loading file details…</span><SkeletonDetail /></>
  if (artifact === 'missing') {
    return seen ? <><ArtifactHead artifact={seen} /><p className="text-muted">this file was deleted.</p></> : <p className="text-muted">file not found. it was deleted, or the link is wrong.</p>
  }
  if ('error' in artifact) return <Note role="alert" tone="danger" label="File unavailable"><p>{artifact.error}</p></Note>
  return (
    <>
      <ArtifactHead artifact={artifact} />
      {(artifact.folder_path || artifact.folder_id !== item?.folder_id) && <Where artifact={artifact} />}
      <ArtifactView artifact={artifact} onTrashed={onTrashed}>
        <Link data-primitive="" data-ui="button" className={`${buttonStyle} button min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse`} to={`/artifacts/${artifact.id}`} viewTransition aria-label="full page" title="full page"><Icon name="page" />full page</Link>
      </ArtifactView>
    </>
  )
}
