import { useQuery, useQueryClient } from '@tanstack/react-query'
import { listingQuery } from './artifactsQuery'
import { type KeyboardEvent, type ReactNode, useId, useLayoutEffect, useRef, useState } from 'react'
import { Link, useLocation, useNavigate } from 'react-router'
import { Glyph, composing, listStep } from '../ui'
import { size } from '../size'
import { shortcuts } from '../shortcuts'
import { type Artifact, type Crumb, type Folder, type Listing, folderUrl, selectIn } from './artifactsApi'

export type Row = { id: string; folder: Folder; file?: undefined } | { id: string; file: Artifact; folder?: undefined }
export const folderRow = (folder: Folder): Row => ({ id: `folder-${folder.id}`, folder })
export const fileRow = (file: Artifact): Row => ({ id: file.id, file })
export type FolderCommand = { folder: Crumb; mode: 'rename' | 'trash' }
const finder = shortcuts['finder columns']
const dragType = 'application/x-nm-artifact'

export function Columns({ listing, folder, selected, items, preview, more, overview, online, onFolderCommand, onFileTrash, onMove }: {
  listing: Listing; folder: string; selected: string | null; items: Artifact[]; preview: ReactNode; more: ReactNode; overview: ReactNode; online: boolean;
  onFolderCommand: (command: FolderCommand) => void; onFileTrash: () => void; onMove: (file: Artifact, to: Folder) => Promise<void>
}) {
  const navigate = useNavigate()
  const { state } = useLocation()
  const listed = [{ id: '', name: 'artifacts' }, ...listing.path]
  // The URL names a folder whose listing is still loading: the columns end at the one it was opened from, with it selected.
  const listedFolder = listed.at(-1)!.id
  const loading = listedFolder !== folder
  const from = loading ? listed.findIndex(({ id }) => id === state?.finderParent) : -1
  const crumbs = from >= 0 ? listed.slice(0, from + 1) : listed
  const file = selected && !selected.startsWith('folder-') ? selected : null
  const strip = useRef<HTMLDivElement>(null)
  const columns = useRef<(HTMLDivElement | null)[]>([])
  const dragged = useRef<Artifact | null>(null)
  const [over, setOver] = useState<string | null>(null)
  const focus = useRef<number | null>(null)
  const last = crumbs.length - 1

  useLayoutEffect(() => {
    if (loading) return
    if (strip.current) strip.current.scrollLeft = strip.current.scrollWidth
    if (focus.current !== null) {
      columns.current[Math.min(focus.current, last)]?.focus()
      focus.current = null
    } else if (document.activeElement === document.body && navigator.userActivation?.hasBeenActive) {
      // A file shown or a folder left (trashed from its menu): the last column holds the user's place.
      columns.current[last]?.focus()
    }
  }, [folder, selected, last, file, loading])

  function go(url: string, level: number, finderParent?: string) {
    focus.current = level
    void navigate(url, { preventScrollReset: true, state: { finderParent } })
  }

  function open(level: number, row: Row) {
    if (row.folder) go(folderUrl(row.folder.id), level, crumbs[level].id)
    else go(selectIn(crumbs[level].id, row.id), level)
  }

  function keys(event: KeyboardEvent, level: number, rows: Row[], selection: string | null) {
    if (event.target !== event.currentTarget || event.defaultPrevented || composing(event) || event.altKey || event.ctrlKey || event.shiftKey) return
    const at = rows.findIndex(({ id }) => id === selection)
    const row = rows[at]
    const next = !event.metaKey && listStep(event.key, at, rows.length)
    if (finder.left.keys.includes(event.key) && !event.metaKey) {
      event.preventDefault()
      // A loading child is selected in the last column, as after its load.
      if (level < last || selected || loading) go(folderUrl(crumbs[level].id), level > 0 ? level - 1 : 0)
      else if (level > 0) go(folderUrl(crumbs[level - 1].id), Math.max(0, level - 2))
    } else if (typeof next === 'number') {
      event.preventDefault()
      if (rows[next] && next !== at) open(level, rows[next])
    } else if (finder.right.keys.includes(event.key) && !event.metaKey && row?.folder) {
      event.preventDefault()
      if (level < last) columns.current[level + 1]?.focus()
      else go(folderUrl(row.folder.id), level + 1, crumbs[level].id)
    } else if (finder.preview.keys.includes(event.key) && !event.metaKey && row?.file) {
      event.preventDefault()
      void navigate(`/artifacts/${encodeURIComponent(row.id)}`)
    } else if (online && finder.rename.keys.includes(event.key) && !event.metaKey && row?.folder) {
      event.preventDefault()
      onFolderCommand({ folder: row.folder, mode: 'rename' })
    } else if (online && finder.delete.keys.includes(event.key) && event.metaKey && row) {
      event.preventDefault()
      if (row.folder) onFolderCommand({ folder: row.folder, mode: 'trash' })
      else onFileTrash()
    }
  }

  return (
    <div className="finder">
      <div className="finder-main">
        <div ref={strip} className="finder-strip">
          {crumbs.map(({ id, name }, level) => (
            <Column key={id} folder={id} name={name} revision={listing} current={id === listedFolder ? items : undefined}
              selected={level < last ? `folder-${crumbs[level + 1].id}` : loading ? `folder-${folder}` : selected} more={id === listedFolder ? more : null}
              columnRef={(node) => { columns.current[level] = node }} onKeyDown={(event, rows, selection) => keys(event, level, rows, selection)}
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
          ))}
        </div>
        {file ? <section className="finder-preview detail-panel" aria-label="preview"><div className="panel-body">{preview}</div></section> : overview}
      </div>
      <nav className="finder-path" aria-label="path">
        {crumbs.map((crumb, level) => (
          <span key={crumb.id} className="finder-crumb">
            {level > 0 && <Glyph name="chevron" />}
            <Link to={folderUrl(crumb.id)} title={crumb.name} aria-current={!file && level === last ? 'page' : undefined}>{crumb.name}</Link>
          </span>
        ))}
        {file && <span className="finder-crumb"><Glyph name="chevron" /><Link to={selectIn(folder, file)} aria-current="page">
          {items.find(({ id }) => id === file)?.name ?? 'selected file'}
        </Link></span>}
      </nav>
    </div>
  )
}

function Column({ folder, name, current, revision, selected, more, columnRef, onKeyDown, rowProps, over }: {
  folder: string; name: string; current?: Artifact[]; revision: Listing; selected: string | null; more: ReactNode;
  columnRef: React.Ref<HTMLDivElement>; onKeyDown: (event: KeyboardEvent, rows: Row[], selected: string | null) => void;
  rowProps: (row: Row) => React.HTMLAttributes<HTMLDivElement>; over: string | null
}) {
  const id = useId()
  const local = current !== undefined
  const ancestor = useQuery({ ...listingQuery(useQueryClient(), folder), enabled: !local })
  const error = ancestor.isError
  const listing = local ? revision : ancestor.data
  const rows = [...(listing?.folders ?? []).map(folderRow), ...(current ?? listing?.items ?? []).map(fileRow)]
  const active = rows.findIndex((row) => row.id === selected)
  const activeId = active >= 0 ? `${id}-${active}` : undefined
  useLayoutEffect(() => {
    const option = activeId && document.getElementById(activeId)
    if (option && selected && option.parentElement === document.activeElement) option.scrollIntoView({ block: 'nearest', inline: 'nearest' })
  }, [activeId, selected])
  return (
    <div className="finder-col">
      {(!local && error) ? <p className="finder-note" role="alert">cannot load this folder.</p>
        : listing == null ? <p className="finder-note" role="status">{listing === null ? 'folder not found.' : 'loading…'}</p>
        : !rows.length && <p className="finder-note">empty folder</p>}
      <div ref={columnRef} className="finder-rows" role="listbox" aria-label={name} aria-activedescendant={activeId} tabIndex={0}
        onFocus={() => { if (activeId) document.getElementById(activeId)?.scrollIntoView({ block: 'nearest', inline: 'nearest' }) }}
        onKeyDown={(event) => onKeyDown(event, rows, selected)}>
        {rows.map((row, index) => {
          const name = row.folder ? row.folder.name : row.file.name
          return <div key={row.id} id={`${id}-${index}`} data-id={row.id} role="option" aria-selected={index === active} title={name}
            className={`finder-row${over === row.id ? ' drop' : ''}`} {...rowProps(row)}>
            <Glyph name={row.folder ? 'folder' : row.file.kind} />
            <span className="finder-name">{name}</span>
            {row.folder ? <Glyph name="chevron" /> : <span className="finder-size">{size(row.file.size)}</span>}
          </div>
        })}
        {more}
      </div>
    </div>
  )
}
