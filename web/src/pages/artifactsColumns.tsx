import { useQuery, useQueryClient } from '@tanstack/react-query'
import { artifactQuery, listingQuery, refreshListings } from './artifactsQuery'
import { type KeyboardEvent, type ReactNode, useId, useLayoutEffect, useRef, useState } from 'react'
import { Link, useLocation, useNavigate, useNavigationType } from 'react-router'
import { Glyph, composing, listStep } from '../ui'
import { notice } from '../notice'
import { size } from '../size'
import { shortcuts } from '../shortcuts'
import { setUrlParams } from '../urlParams'
import { useDismissOnEscape } from '../ListDetail'
import { type Artifact, type Crumb, type Folder, type Listing, folderUrl, selectIn } from './artifactsApi'

export type Row = { id: string; folder: Folder; file?: undefined } | { id: string; file: Artifact; folder?: undefined }
export const folderRow = (folder: Folder): Row => ({ id: `folder-${folder.id}`, folder })
export const fileRow = (file: Artifact): Row => ({ id: file.id, file })
export type FolderCommand = { folder: Crumb; mode: 'rename' | 'trash' }
type Ring = { folder: string; id: string }
type PreviewContext = { key: string; folder: string; selected: string | null; ringed: string | null }
const finder = shortcuts['finder columns']
const dragType = 'application/x-nm-artifact'
// Each column's scroll and ringed row per history entry, so Back or Forward returns to it.
const scrolls = new Map<string, number>()
const rings = new Map<string, Ring>()
// True while the Finder puts focus back on its last column by script: that column keeps its scroll (restored on Back).
let landing = false

function savedRing(key: string, folder: string, pop: boolean, selected: string | null): Ring | null {
  if (!pop || selected) return null
  const saved = rings.get(key)
  return saved?.folder === folder ? saved : null
}

function isRingGone(ring: Ring | null, listed: boolean, present: boolean, loadedAll: boolean, saw: string | null) {
  return !!ring && listed && !present && (loadedAll || saw === ring.id)
}

function isRingStale(ring: Ring | null, folder: string, selected: string | null, gone: boolean) {
  if (!ring) return false
  return ring.folder !== folder || gone || (!!selected && selected !== ring.id)
}

function sameRing(a: Ring | null, b: Ring | null) {
  return a?.id === b?.id && a?.folder === b?.folder
}

// Escape closes the preview as it closes a list's panel; focus goes back to the file's column (the last one), on
// the closed file's row, so ↓ and ↑ go on from it. Another file selected, another folder, or the row leaving the
// refreshed listing drops that ring; Back restores the ring saved for its history entry.
function useHistoryRing(folder: string, listed: boolean, selected: string | null, items: Artifact[], total: number) {
  const { key } = useLocation()
  const pop = useNavigationType() === 'POP'
  const [closed, setClosed] = useState<Ring | null>(() => savedRing(key, folder, pop, selected))
  const lastKey = useRef(key)
  const sawClosed = useRef<string | null>(null)
  if (lastKey.current !== key) {
    lastKey.current = key
    const next = savedRing(key, folder, pop, selected)
    if (pop && !selected && !sameRing(closed, next)) setClosed(next)
  }
  const present = !!closed && items.some(({ id }) => id === closed.id)
  if (listed && present) sawClosed.current = closed.id
  const gone = isRingGone(closed, listed, present, items.length >= total, sawClosed.current)
  const stale = isRingStale(closed, folder, selected, gone)
  if (stale) {
    if (sawClosed.current === closed?.id) sawClosed.current = null
    setClosed(null)
  }
  const active = !selected && !stale ? closed : null
  useLayoutEffect(() => {
    if (active) rings.set(key, active)
    else rings.delete(key)
  }, [key, active])
  return {
    key,
    ringed: active?.id ?? null,
    hasRing: !!active && present,
    remember: (id: string) => setClosed({ folder, id }),
    clear: (id: string) => setClosed((current) => current?.id === id ? null : current),
  }
}

function samePreviewContext(a: PreviewContext, b: PreviewContext) {
  return a.key === b.key && a.folder === b.folder && a.selected === b.selected && a.ringed === b.ringed
}

// Revalidates a file before Space opens its full page. Any change in history entry, folder, selection, ring,
// navigation intent, newer Space press, or unmount invalidates the active token before completion is accepted.
function usePreviewRevalidation(context: PreviewContext, clearRing: (id: string) => void) {
  const client = useQueryClient()
  const navigate = useNavigate()
  const { key, folder, selected, ringed } = context
  const state = useRef({ token: 0, context })

  useLayoutEffect(() => {
    state.current = { token: state.current.token + 1, context: { key, folder, selected, ringed } }
    return () => { state.current.token += 1 }
  }, [key, folder, selected, ringed])

  const cancel = () => { state.current.token += 1 }

  function open(item: Artifact) {
    const token = ++state.current.token
    const started = state.current.context
    const current = () => state.current.token === token && samePreviewContext(state.current.context, started)
    void client.fetchQuery({ ...artifactQuery(client, item.id), staleTime: 0 }).then(({ shown }) => {
      if (!current()) return
      if (shown.value === null) {
        clearRing(item.id)
        if (started.selected !== item.id) {
          void refreshListings(client)
          notice.error(`${item.name} was deleted.`, { id: `artifact:${item.id}:missing` })
        }
        return
      }
      void navigate(`/artifacts/${encodeURIComponent(item.id)}`)
    }, () => {
      if (!current()) return
      void navigate(`/artifacts/${encodeURIComponent(item.id)}`)
    })
  }

  return { open, cancel }
}

export function Columns({ listing, path, folder, selected, items, preview, more, overview, online, onFolderCommand, onFileTrash, onMove }: {
  listing: Listing; path: Crumb[]; folder: string; selected: string | null; items: Artifact[]; preview: ReactNode; more: ReactNode; overview: ((ringed: boolean) => ReactNode) | null; online: boolean;
  onFolderCommand: (command: FolderCommand) => void; onFileTrash: (file: Artifact) => void; onMove: (file: Artifact, to: Folder) => Promise<void>
}) {
  const crumbs = [{ id: '', name: 'artifacts' }, ...path]
  // While the URL's folder loads, `listing` is the last folder listed: its column keeps its rows, and the loading
  // folder's column shows its placeholder.
  const listedFolder = listing.path.at(-1)?.id ?? ''
  const file = selected && !selected.startsWith('folder-') ? selected : null
  const workspace = useRef<HTMLDivElement>(null)
  const [available, setAvailable] = useState(0)
  const columns = useRef<(HTMLDivElement | null)[]>([])
  const dragged = useRef<Artifact | null>(null)
  const [over, setOver] = useState<string | null>(null)
  const focus = useRef<number | null>(null)
  const last = crumbs.length - 1
  const ancestors = Math.min(last, Math.max(0, Math.floor((available - 640) / 216)))
  const first = last - ancestors
  const previewPanel = useRef<HTMLElement>(null)
  const ring = useHistoryRing(folder, listedFolder === folder, selected, items, listing.total)
  const previewRequest = usePreviewRevalidation({ key: ring.key, folder, selected, ringed: ring.ringed }, ring.clear)
  useDismissOnEscape(previewPanel, () => {
    if (!file) return false
    previewRequest.cancel()
    focus.current = last
    ring.remember(file)
    void setUrlParams({ id: null })
    return true
  })

  useLayoutEffect(() => {
    const node = workspace.current!
    const measure = () => {
      setAvailable(node.clientWidth)
    }
    measure()
    const observer = new ResizeObserver(measure)
    observer.observe(node)
    return () => observer.disconnect()
  }, [])

  useLayoutEffect(() => {
    if (focus.current !== null) {
      columns.current[Math.max(first, Math.min(focus.current, last))]?.focus()
      focus.current = null
    } else if (document.activeElement === document.body && navigator.userActivation?.hasBeenActive) {
      // A file shown or a folder left (trashed from its menu): the last column holds the user's place.
      landing = true
      columns.current[last]?.focus()
      landing = false
    }
  }, [folder, selected, last, file, first])

  // Each move names the folder path it opens, so the page knows that folder while its listing loads.
  // A file opened while a search is typed keeps the search: the list shows its results with the file open.
  // A folder opened is browsed, as its link would: a search typed elsewhere would only hide its contents.
  // ↓ and ↑ replace the history entry, as in a list; every other move adds one.
  function go(path: Crumb[], level: number, file?: string, push = true) {
    previewRequest.cancel()
    focus.current = level
    void setUrlParams({ folder: path.at(-1)?.id ?? null, id: file ?? null, everywhere: null, ...(!file && { q: null }) }, { push, state: { finderPath: path } })
  }
  const pathTo = (level: number) => path.slice(0, level)

  function open(level: number, row: Row, push?: boolean) {
    if (row.folder) go([...pathTo(level), row.folder], level, undefined, push)
    else go(pathTo(level), level, row.id, push)
  }

  function keys(event: KeyboardEvent, level: number, rows: Row[], selection: string | null, focused: string | null) {
    if (event.target !== event.currentTarget || event.defaultPrevented || composing(event) || event.altKey || event.ctrlKey || event.shiftKey) return
    const at = rows.findIndex(({ id }) => id === selection)
    // The keys act on the selected row, else on the ringed one (as Enter on a list's focused row).
    const row = rows[at] ?? rows.find(({ id }) => id === focused)
    const next = !event.metaKey && listStep(event.key, at >= 0 ? at : rows.findIndex(({ id }) => id === focused), rows.length)
    if (finder.left.keys.includes(event.key) && !event.metaKey) {
      event.preventDefault()
      if (level < last || selected) go(pathTo(level), level > 0 ? level - 1 : 0)
      // Nothing selected in the open folder's column: its folder stays selected in the parent column.
      else if (level > first) { previewRequest.cancel(); columns.current[level - 1]?.focus() }
      else if (level > 0) go(pathTo(level - 1), level - 1)
    } else if (typeof next === 'number') {
      event.preventDefault()
      if (rows[next] && next !== at) open(level, rows[next], false)
    } else if (finder.right.keys.includes(event.key) && !event.metaKey && row?.folder) {
      event.preventDefault()
      if (level < last) { previewRequest.cancel(); columns.current[level + 1]?.focus() }
      else go([...pathTo(level), row.folder], level + 1)
    } else if (finder.preview.keys.includes(event.key) && !event.metaKey && row) {
      // A folder has no preview; Space must not scroll the column either.
      event.preventDefault()
      if (event.repeat) return
      if (row.file) previewRequest.open(row.file)
    } else if (online && finder.rename.keys.includes(event.key) && !event.metaKey && row?.folder) {
      event.preventDefault()
      previewRequest.cancel()
      onFolderCommand({ folder: row.folder, mode: 'rename' })
    } else if (online && finder.delete.keys.includes(event.key) && event.metaKey && row) {
      event.preventDefault()
      // A held ⌘⌫ moves one item: each move selects the next row, so a repeat would trash it too.
      if (event.repeat) return
      previewRequest.cancel()
      if (row.folder) onFolderCommand({ folder: row.folder, mode: 'trash' })
      else onFileTrash(row.file)
    } else if (event.key === 'Backspace') {
      // The column owns Backspace: WebKit would otherwise go back in history.
      event.preventDefault()
    }
  }

  return (
    <div className="finder flex flex-1 flex-col min-h-0">
      <div ref={workspace} className="finder-main flex flex-1 min-h-[12rem] min-w-0">
        <div className="finder-strip flex min-w-0 shrink-0 [&>.finder-col:last-child]:w-[min(var(--browser-w),var(--finder-open))]" style={{ '--finder-open': `${Math.max(320, available - 320 - ancestors * 216)}px` } as React.CSSProperties}>
          {crumbs.slice(first).map(({ id, name }, index) => {
            const level = first + index
            return (
            <Column key={id} folder={id} name={name} revision={listing} current={id === listedFolder ? items : undefined}
              selected={level < last ? `folder-${crumbs[level + 1].id}` : selected} last={level === last} more={level === last ? more : null}
              focused={level === last ? ring.ringed : null}
              columnRef={(node) => { columns.current[level] = node }} onKeyDown={(event, rows, selection, focused) => keys(event, level, rows, selection, focused)}
              rowProps={(row) => ({
                onClick: () => { columns.current[level]?.focus(); open(level, row) },
                draggable: online && !!row.file,
                onDragStart: online && row.file ? (event) => {
                  dragged.current = row.file!
                  event.dataTransfer.setData(dragType, row.id)
                  event.dataTransfer.effectAllowed = 'move'
                } : undefined,
                onDragEnd: () => { dragged.current = null; setOver(null) },
                onDragOver: row.folder ? (event) => {
                  if (!dragged.current || dragged.current.folder_id === row.folder!.id || !event.dataTransfer.types.includes(dragType)) return
                  event.preventDefault()
                  event.dataTransfer.dropEffect = 'move'
                } : undefined,
                onDragEnter: row.folder ? (event) => {
                  if (dragged.current && dragged.current.folder_id !== row.folder!.id && event.dataTransfer.types.includes(dragType)) setOver(row.id)
                } : undefined,
                onDragLeave: () => setOver((current) => current === row.id ? null : current),
                onDrop: row.folder ? (event) => {
                  const file = dragged.current
                  if (!file || file.id !== event.dataTransfer.getData(dragType) || file.folder_id === row.folder!.id) return
                  event.preventDefault()
                  dragged.current = null
                  setOver(null)
                  void onMove(file, row.folder!)
                } : undefined,
              })} over={over} />
            )
          })}
        </div>
        {file ? <section ref={previewPanel} className="finder-preview detail-panel flex-1 min-w-0 border-l-0 overflow-auto" aria-label="preview"><div className="panel-body px-7 pt-5 pb-10 [&>.event-kind:first-child]:mt-0 [&>.event-kind:first-child]:pr-0">{preview}</div></section> : overview?.(ring.hasRing)}
      </div>
      <nav className="finder-path flex max-h-[40dvh] shrink-0 flex-wrap items-center gap-[2px] min-h-[var(--spacing-control)] px-[calc(var(--spacing-gutter)-6px)] overflow-y-auto bg-toolbar font-mono text-2xs wrap-anywhere" aria-label="path">
        {crumbs.map((crumb, level) => (
          <span key={crumb.id} className="finder-crumb inline-flex min-w-0 max-w-full items-center text-muted [&>.glyph]:size-[12px] [&>.glyph]:shrink-0 [&>a]:min-w-0 [&>a]:flex [&>a]:min-h-target-pointer [&>a]:items-center [&>a]:px-[6px] pointer-coarse:[&>a]:min-h-target-coarse [&>a]:text-inherit [&>a[aria-current]]:text-fg">
            {level > 0 && <Glyph name="chevron" />}
            <Link to={folderUrl(crumb.id)} title={crumb.name} aria-current={!file && level === last ? 'page' : undefined}>{crumb.name}</Link>
          </span>
        ))}
        {file && <span className="finder-crumb inline-flex min-w-0 max-w-full items-center text-muted [&>.glyph]:size-[12px] [&>.glyph]:shrink-0 [&>a]:min-w-0 [&>a]:flex [&>a]:min-h-target-pointer [&>a]:items-center [&>a]:px-[6px] pointer-coarse:[&>a]:min-h-target-coarse [&>a]:text-inherit [&>a[aria-current]]:text-fg"><Glyph name="chevron" /><Link to={selectIn(folder, file)} aria-current="page">
          {items.find(({ id }) => id === file)?.name ?? 'selected file'}
        </Link></span>}
      </nav>
    </div>
  )
}

// `focused` is a row with the column's focus but not selected (the file whose preview Escape closed).
function Column({ folder, name, current, revision, selected, focused, last, more, columnRef, onKeyDown, rowProps, over }: {
  folder: string; name: string; current?: Artifact[]; revision: Listing; selected: string | null; focused: string | null; last: boolean; more: ReactNode;
  columnRef: (node: HTMLDivElement | null) => void; onKeyDown: (event: KeyboardEvent, rows: Row[], selected: string | null, focused: string | null) => void;
  rowProps: (row: Row) => React.HTMLAttributes<HTMLDivElement>; over: string | null
}) {
  const id = useId()
  const local = current !== undefined
  const ancestor = useQuery({ ...listingQuery(useQueryClient(), folder), enabled: !local })
  const error = ancestor.isError
  const listing = local ? revision : ancestor.data
  const rows = [...(listing?.folders ?? []).map(folderRow), ...(current ?? listing?.items ?? []).map(fileRow)]
  const active = rows.findIndex((row) => row.id === selected)
  const shown = active >= 0 ? active : rows.findIndex((row) => row.id === focused)
  const activeId = shown >= 0 ? `${id}-${shown}` : undefined
  const box = useRef<HTMLDivElement>(null)
  const { key } = useLocation()
  const pop = useNavigationType() === 'POP'
  // Back or Forward returns the column to its scroll for that entry. Otherwise a new selection (a deep link, a move
  // from another column, its rows arriving) scrolls into view in this column only; the column keeps the user's own
  // scroll while its selection stays.
  const placed = useRef<{ key?: string; active?: string }>({})
  useLayoutEffect(() => {
    const node = box.current
    if (!node || !rows.length) return
    const before = placed.current
    placed.current = { key, active: activeId }
    const saved = pop && before.key !== key ? scrolls.get(`${key} ${folder}`) : undefined
    const option = activeId && document.getElementById(activeId)
    if (saved !== undefined) node.scrollTop = saved
    else if (option && activeId !== before.active) {
      const view = node.getBoundingClientRect(), row = option.getBoundingClientRect()
      node.scrollTop += Math.min(0, Math.floor(row.top - view.top)) || Math.max(0, Math.ceil(row.bottom - view.bottom))
    }
  }, [key, activeId, rows.length > 0])
  useLayoutEffect(() => {
    const node = box.current!
    return () => void scrolls.set(`${key} ${folder}`, node.scrollTop)
  }, [key, folder])
  return (
    <div className="finder-col flex flex-col flex-none w-[var(--browser-w)] min-w-0 border-r border-line-soft has-[+.finder-col]:w-[216px] has-[+.finder-col]:bg-canvas">
      {(!local && error) ? <p className="finder-note m-0 px-[12px] py-[8px] text-muted text-(length:--text-2xs)" role="alert">cannot load this folder.</p>
        : listing == null ? <p className="finder-note m-0 px-[12px] py-[8px] text-muted text-(length:--text-2xs)" role="status">{listing === null ? 'folder not found.' : 'loading…'}</p>
        : !rows.length && <p className="finder-note m-0 px-[12px] py-[8px] text-muted text-(length:--text-2xs)">empty folder</p>}
      <div ref={(node) => { box.current = node; columnRef(node) }} className="finder-rows flex-1 min-h-0 p-[4px] overflow-y-auto focus-visible:-outline-offset-2 focus-visible:has-[>.finder-row.focused]:outline-none focus-visible:[&>.focused]:outline-2 focus-visible:[&>.focused]:outline-fg focus-visible:[&>.focused]:-outline-offset-2 focus:[&>[aria-selected=true]]:font-medium" data-current={last || undefined} role="listbox" aria-label={name} aria-activedescendant={activeId} tabIndex={0}
        // A key that moves focus here (Tab, an arrow) shows the selected row; a press keeps the rows under the pointer.
        onFocus={(event) => { if (activeId && !landing && event.currentTarget.matches(':focus-visible')) document.getElementById(activeId)?.scrollIntoView({ block: 'nearest', inline: 'nearest' }) }}
        onKeyDown={(event) => onKeyDown(event, rows, selected, focused)}>
        {rows.map((row, index) => {
          const name = row.folder ? row.folder.name : row.file.name
          return <div key={row.id} id={`${id}-${index}`} role="option" aria-selected={index === active} title={name}
            className={`finder-row flex items-center gap-[10px] min-h-[47px] px-3 py-2 font-mono text-md/[1.35] cursor-default select-none [&>.glyph]:flex-none [&>.glyph]:text-muted [&>*]:pointer-events-none ${over === row.id ? 'drop bg-[color-mix(in_srgb,var(--color-fg)_24%,transparent)]' : 'aria-selected:bg-selected odd:[&:not([aria-selected=true])]:bg-stripe [@media(hover:hover)_and_(pointer:fine)]:[&:not([aria-selected=true])]:hover:bg-hover'}${index === shown && index !== active ? ' focused' : ''}`} {...rowProps(row)}>
            <Glyph name={row.folder ? 'folder' : row.file.kind} />
            <span className="finder-name flex-1 min-w-0 wrap-anywhere">{name}</span>
            {row.folder ? <Glyph name="chevron" /> : <span className="finder-size flex-none font-mono font-normal text-2xs text-muted">{size(row.file.size)}</span>}
          </div>
        })}
        {more}
      </div>
    </div>
  )
}
