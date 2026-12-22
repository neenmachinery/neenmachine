import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef, useState } from 'react'
import { Link, useNavigate } from 'react-router'
import { UnknownWrite } from '../api'
import { Dialog, openDialog } from '../Dialog'
import { ListDetail } from '../ListDetail'
import { notice } from '../notice'
import { SkeletonBody } from '../Skeleton'
import { size } from '../size'
import { Time } from '../Time'
import { buttonStyle, Button, Glyph, Note, PageHeader, SearchField, Facts, StatusBadge } from '../ui'
import { setUrlParams, useUrlParams, useUrlSearch } from '../urlParams'
import { When, artifactBrowser, artifactKind, artifactShell, artifactStatus, artifactWorkspace } from './artifacts'
import { ArtifactRefusal, failure } from './artifactCommands'
import { type Crumb, type Restored, type TrashEntry, kindLabel, restoredUrl } from './artifactsApi'
import { artifactWrite, goneFromTrash, refreshArtifacts, restoreFromTrash, restoredText, trashLimit, trashQuery, unknownWriteReason, useArtifactsOnline } from './artifactsQuery'

type Row = { id: string; entry: TrashEntry; restored?: Restored }

const where = (entry: TrashEntry) => entry.path.map(({ name }) => name).join(' / ') || 'artifacts'
const type = (entry: TrashEntry) => entry.root_type === 'folder' ? 'folder' : kindLabel({ name: entry.name, mime: '', kind: entry.kind ?? 'other' })
// Earlier deletes inside a folder entry: they must leave Trash before the folder can be deleted permanently.
// shortcut: only entries in the loaded newest 200 are seen; the server still refuses the rest.
const heldBy = (entry: TrashEntry, listed: TrashEntry[]) =>
  entry.root_type === 'folder' ? listed.filter((other) => other.path.some(({ id }) => id === entry.root_id)) : []
// The nearest original folder that is itself in Trash: a restore before it goes to the top level. Same shortcut as heldBy.
const parentInTrash = (entry: TrashEntry, listed: TrashEntry[]) =>
  entry.path.filter(({ id }) => listed.some((other) => other.root_type === 'folder' && other.root_id === id)).at(-1)
const placeOf = ({ path }: Restored) => path.at(-1)?.name ?? 'artifacts'
const contents = ({ folders, files, size: bytes }: TrashEntry) =>
  `${folders.toLocaleString('en-US')} ${folders === 1 ? 'folder' : 'folders'} · ${files.toLocaleString('en-US')} ${files === 1 ? 'file' : 'files'} · ${size(bytes)}`

// The artifacts Trash: one row per delete, newest first. Restore and permanent delete act on that delete only.
export function Trash() {
  const client = useQueryClient()
  const navigate = useNavigate()
  const online = useArtifactsOnline()
  const [box, setBox] = useUrlSearch({ drop: ['id'] })
  const search = useUrlParams().get('q') ?? ''
  const query = useQuery(trashQuery(search.slice(0, 4096)))
  // Restored rows stay listed until the view closes, with where they went.
  const [restored, setRestored] = useState<Map<string, Row>>(new Map())
  const [purging, setPurging] = useState<TrashEntry>()
  const listed = query.data?.items ?? []
  const rows: Row[] = [...restored.values(), ...listed.filter(({ id }) => !restored.has(id)).map((entry) => ({ id: entry.id, entry }))]
  const show = (url: string) => void navigate(url)
  const searchBox = useRef<HTMLDivElement>(null)
  // Arriving by the Trash link, which left with the folder view: focus goes to the list, not the page.
  // Not on a fresh page load, like the folder view.
  const loaded = !query.isPending
  useEffect(() => {
    if (loaded && navigator.userActivation?.hasBeenActive !== false && document.activeElement === document.body) {
      document.querySelector<HTMLElement>('main .list-column')?.focus()
    }
  }, [loaded])

  const restore = async (entry: TrashEntry) => {
    const result = await restoreFromTrash(client, entry, show)
    setRestored((prior) => new Map(prior).set(entry.id, { id: entry.id, entry, restored: result }))
  }

  return (
    <main className={`${artifactShell} ${artifactBrowser} artifact-trash-view [&>header]:mx-gutter [&>header]:mt-3`}>
      <title>trash · artifacts · neenmachine</title>
      <PageHeader title="Trash" description="Restore or permanently delete files and folders." action={
        <Link data-primitive="" data-ui="button" className={`${buttonStyle} button min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse`} to="/artifacts" aria-label="back to artifacts">artifacts</Link>
      } />
      <div className="mx-gutter my-2 bg-toolbar p-2">
        <div ref={searchBox} className="flex min-w-0 flex-1 [&>.search-field]:w-full [&_input]:min-w-0" role="search">
          <SearchField value={box} onChange={setBox} label="search trash by name" placeholder="search trash" />
        </div>
      </div>
      {!online && <p className={artifactStatus} role="status">offline · changes are unavailable.</p>}
      {query.isPending ? <SkeletonBody shape="trash" status="loading trash…" />
        : query.isError && !query.data ? <Note className="mx-gutter" tone="danger" label="Trash unavailable" role="alert">
          <p>{query.error instanceof TypeError ? 'cannot load trash. the artifacts service did not answer.'
            : query.error instanceof ArtifactRefusal && query.error.status >= 500 ? `cannot load trash. the artifacts service failed (${query.error.status}).`
            : failure(query.error)}</p>
          <Button onClick={() => void query.refetch()}>retry</Button>
        </Note>
        : <div className={`${artifactWorkspace} [&_.row>a]:py-1 [&_.rows>.row:nth-child(odd):not([data-current],[data-picked])]:bg-stripe`}>
          <ListDetail items={rows} backLabel="back to trash" selectionMode="single"
            group={(row) => (row.restored ? 'restored' : 'in trash')}
            title={(row) => <><Glyph name={row.entry.root_type === 'folder' ? 'folder' : row.entry.kind ?? 'file'} />
              <span className="flex min-w-0 flex-1 flex-col"><span className="row-title wrap-anywhere">{row.restored?.name ?? row.entry.name}</span>
                {row.restored ? <span className="row-note wrap-anywhere text-muted text-(length:--text-2xs) font-normal">restored to {placeOf(row.restored)}{row.restored.renamed_from ? ` as ${row.restored.name}` : ''}</span>
                  : <span className="row-where wrap-anywhere block text-muted text-(length:--text-2xs) font-normal">{where(row.entry)}</span>}</span></>}
            meta={(row) => <>
              <span className={artifactKind}>{type(row.entry)}</span>
              <When iso={row.entry.deleted_at} />
            </>}
            href={() => null}
            panel={(id, row) => row
              // Keyed by entry: its pending restore belongs to that entry, not to the next one shown.
              ? <TrashPanel key={row.id} row={row} online={online} held={heldBy(row.entry, listed)} parent={parentInTrash(row.entry, listed)}
                onRestore={() => restore(row.entry)} onPurge={() => setPurging(row.entry)} />
              : <Gone />}
          >
            {!rows.length && <div className="empty-state px-gutter py-4 text-muted [&_p]:m-0 [&_p]:mb-2.5">
              {search ? <><p>no matches</p><Button onClick={() => {
                setBox('')
                searchBox.current?.querySelector('input')?.focus()
              }}>show all</Button></>
                : <><p>trash is empty</p><p className="text-muted">deleted files and folders stay here until you restore them or delete them permanently.</p></>}
            </div>}
            {query.data && query.data.total > query.data.items.length && <p className="list-note m-0 px-gutter py-3" role="status">
              showing the newest {trashLimit} of {query.data.total.toLocaleString('en-US')}. search to find older items.</p>}
          </ListDetail>
        </div>}
      {purging && <PurgeDialog entry={purging} onClose={() => setPurging(undefined)} onPurged={(gone) => {
        if (gone) notice.error(`${purging.name} was already restored or deleted.`)
        else notice.success(`deleted ${purging.name} permanently.`)
        void setUrlParams({ id: null })
      }} />}
    </main>
  )
}

// An entry restored or deleted elsewhere leaves the panel; focus stays on the panel's note, not the page.
function Gone() {
  const note = useRef<HTMLParagraphElement>(null)
  useEffect(() => { if (document.activeElement === document.body) note.current?.focus() }, [])
  return <p ref={note} className="text-muted" tabIndex={-1}>this item is no longer in trash.</p>
}

function TrashPanel({ row: { entry, restored }, online, held, parent, onRestore, onPurge }: {
  row: Row; online: boolean; held: TrashEntry[]; parent?: Crumb; onRestore: () => Promise<void>; onPurge: () => void
}) {
  const [busy, setBusy] = useState(false)
  const shown = useRef<HTMLAnchorElement>(null)
  // The restore button leaves with the restore; focus goes to where the item went, not to the page.
  useEffect(() => {
    if (restored && (!document.activeElement || document.activeElement === document.body)) shown.current?.focus()
  }, [restored])
  return <>
    <h2 className="artifact-name wrap-anywhere">{restored?.name ?? entry.name}</h2>
    <StatusBadge tone={restored ? 'good' : 'neutral'}>{restored ? 'restored' : 'in trash'}</StatusBadge>
    <Facts rows={[
      ['was in', where(entry)],
      ['deleted', <Time iso={entry.deleted_at} />],
      ['contents', entry.root_type === 'folder' ? contents(entry) : null],
      ['size', entry.root_type === 'file' ? size(entry.size) : null],
    ]} />
    {restored ? <div className="artifact-actions flex flex-wrap items-center gap-[6px] m-0 mt-[16px] [@media(max-width:700px)]:[&>.button]:min-h-[var(--spacing-target-coarse)]" role="status">
      <p>{restoredText(restored, entry.path)}</p>
      <Link ref={shown} data-primitive="" data-ui="button" className={`${buttonStyle} button min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse`} to={restoredUrl(restored)}>show in {placeOf(restored)}</Link>
    </div> : <>
      {parent && <Note tone="warn"><p>{parent.name} is also in trash. restore it first to put this back where it was.</p></Note>}
      {!!held.length && <Note tone="warn"><p>
        {held.length === 1 ? `${held[0].name} was` : `${held.length} items were`} deleted from it earlier and {held.length === 1 ? 'is' : 'are'} still in trash.
        restore or delete {held.length === 1 ? 'it' : 'them'} first to delete this permanently.</p></Note>}
      <div className="artifact-actions flex flex-wrap items-center gap-[6px] m-0 mt-[16px] [@media(max-width:700px)]:[&>.button]:min-h-[var(--spacing-target-coarse)]">
        <Button compact className="primary" busy={busy} disabled={!online} onClick={() => {
          setBusy(true)
          onRestore().catch(() => setBusy(false))
        }}>{busy ? 'restoring…' : 'restore'}</Button>
        <Button className="danger" aria-haspopup="dialog" disabled={!online || busy || !!held.length} onClick={(event) => openDialog(event, onPurge)}>delete permanently</Button>
      </div>
    </>}
  </>
}

function PurgeDialog({ entry, onClose, onPurged }: { entry: TrashEntry; onClose: () => void; onPurged: (gone: boolean) => void }) {
  const client = useQueryClient()
  const online = useArtifactsOnline()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  return <Dialog open title={`delete ${entry.name} permanently?`} intent="danger" busy={busy} onOpenChange={onClose}
    description={`${entry.root_type === 'folder' ? `${contents(entry)}. ` : ''}this cannot be undone.${entry.root_type === 'folder' || entry.kind === 'html' ? ' published pages keep their own copy.' : ''}`}>
    {(cancel, complete) => <>
      {error && <p className="form-error m-0 text-(length:--text-2xs) text-danger empty:hidden" role="alert">{error}</p>}
      <div className="actions flex flex-wrap items-center gap-1.5 dialog-actions mt-2.5">{cancel}
        <Button className="danger" busy={busy} disabled={!online} onClick={async () => {
          setBusy(true)
          setError('')
          try {
            await artifactWrite(client, 'DELETE', `/trash/${encodeURIComponent(entry.id)}`)
            complete(() => onPurged(false))
          } catch (error) {
            if (goneFromTrash(error)) {
              void refreshArtifacts(client)
              complete(() => onPurged(true))
            } else setError(error instanceof UnknownWrite ? `delete not confirmed. ${unknownWriteReason(error)} trash was refreshed.` : failure(error))
          } finally { setBusy(false) }
        }}>{busy ? 'deleting…' : 'delete permanently'}</Button>
      </div>
    </>}
  </Dialog>
}
