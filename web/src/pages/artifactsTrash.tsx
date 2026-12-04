import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef, useState } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router'
import { UnknownWrite } from '../api'
import { Dialog } from '../Dialog'
import { ListDetail } from '../ListDetail'
import { notice } from '../notice'
import { SkeletonBody } from '../Skeleton'
import { size } from '../size'
import { Time } from '../Time'
import { CutStart, Glyph, PageHeader, SearchField } from '../ui'
import { useUrlSearch } from '../useUrlSearch'
import { Crumbs, When } from './artifacts'
import { ArtifactRefusal, failure } from './artifactCommands'
import { type Crumb, type Restored, type TrashEntry, kindLabel, restoredUrl } from './artifactsApi'
import { artifactWrite, goneFromTrash, refreshArtifacts, restoreFromTrash, restoredText, trashLimit, trashQuery, useArtifactsOnline } from './artifactsQuery'

type Row = { id: string; entry: TrashEntry; restored?: Restored }

const where = (entry: TrashEntry) => entry.path.map(({ name }) => name).join(' / ') || 'artifacts'
const type = (entry: TrashEntry) => entry.root_type === 'folder' ? 'folder' : kindLabel({ name: entry.name, mime: '', kind: entry.kind ?? 'other' })
const days = (iso: string) => Math.max(0, Math.ceil((new Date(iso).getTime() - Date.now()) / 86_400_000))
const purges = (entry: TrashEntry) => `purges in ${days(entry.purge_at)} d`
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
  const [params, setParams] = useSearchParams()
  const search = params.get('q') ?? ''
  const query = useQuery(trashQuery(search.slice(0, 4096)))
  // Restored rows stay listed until the view closes, with where they went.
  const [restored, setRestored] = useState<Map<string, Row>>(new Map())
  const [purging, setPurging] = useState<TrashEntry>()
  const listed = query.data?.items ?? []
  const rows: Row[] = [...restored.values(), ...listed.filter(({ id }) => !restored.has(id)).map((entry) => ({ id: entry.id, entry }))]
  const show = (url: string) => void navigate(url)
  const searchBox = useRef<HTMLDivElement>(null)
  // Arriving by the Trash link (it left with the folder view) or after "clear search" (it left with the empty result):
  // focus goes to the list, not the page. Not on a fresh page load, like the folder view.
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
    <main className="artifacts artifacts-browser artifact-trash-view">
      <title>trash · artifacts · neenmachine</title>
      <PageHeader title={<Crumbs path={[]} current="trash" />}>
        <div ref={searchBox} className="artifact-search" role="search">
          <SearchField value={box} onChange={setBox} label="search trash by name" placeholder="search trash" />
        </div>
      </PageHeader>
      {!online && <p className="artifact-status" role="status">offline · changes are unavailable.</p>}
      {query.isPending ? <SkeletonBody shape="trash" status="loading trash…" />
        : query.isError && !query.data ? <div className="empty-state" role="alert">
          <p>{query.error instanceof TypeError || (query.error instanceof ArtifactRefusal && query.error.status >= 500)
            ? 'cannot load trash. the artifacts service did not answer.' : failure(query.error)}</p>
          <button type="button" className="button" onClick={() => void query.refetch()}>retry</button>
        </div>
        : <div className="artifact-workspace">
          <ListDetail items={rows} backLabel="back to trash" selectionMode="single"
            group={(row) => (row.restored ? 'restored' : 'in trash')}
            title={(row) => <><Glyph name={row.entry.root_type === 'folder' ? 'folder' : row.entry.kind ?? 'file'} />
              <span className="row-text"><span className="row-title">{row.restored?.name ?? row.entry.name}</span>
                {row.restored ? <span className="row-note">restored to {placeOf(row.restored)}{row.restored.renamed_from ? ` as ${row.restored.name}` : ''}</span>
                  : <CutStart className="row-where">{where(row.entry)}</CutStart>}</span></>}
            meta={(row) => <>
              <span className="cell kind">{type(row.entry)}</span>
              <span className="cell size">{row.restored ? '' : purges(row.entry)}</span>
              <When iso={row.entry.deleted_at} />
            </>}
            href={() => null}
            panel={(id, row) => row
              // Keyed by entry: its pending restore belongs to that entry, not to the next one shown.
              ? <TrashPanel key={row.id} row={row} online={online} held={heldBy(row.entry, listed)} parent={parentInTrash(row.entry, listed)}
                onRestore={() => restore(row.entry)} onPurge={() => setPurging(row.entry)} />
              : <Gone />}
          >
            {!rows.length && <div className="empty-state">
              {search ? <><p>no matches</p><button type="button" className="button" onClick={() => {
                setBox('')
                searchBox.current?.querySelector('input')?.focus()
              }}>clear search</button></>
                : <><p>trash is empty</p><p className="muted">deleted files and folders stay here for 30 days.</p></>}
            </div>}
            {query.data && query.data.total > query.data.items.length && <p className="list-note" role="status">
              showing the newest {trashLimit} of {query.data.total.toLocaleString('en-US')}. search to find older items.</p>}
          </ListDetail>
        </div>}
      {purging && <PurgeDialog entry={purging} onClose={() => setPurging(undefined)} onPurged={(gone) => {
        if (gone) notice.error(`${purging.name} was already restored or deleted.`)
        else notice.success(`deleted ${purging.name} permanently.`)
        setParams((current) => { const next = new URLSearchParams(current); next.delete('id'); return next }, { replace: true })
      }} />}
    </main>
  )
}

// An entry restored or deleted elsewhere leaves the panel; focus stays on the panel's note, not the page.
function Gone() {
  const note = useRef<HTMLParagraphElement>(null)
  useEffect(() => { if (document.activeElement === document.body) note.current?.focus() }, [])
  return <p ref={note} className="muted" tabIndex={-1}>this item is no longer in trash.</p>
}

function TrashPanel({ row: { entry, restored }, online, held, parent, onRestore, onPurge }: {
  row: Row; online: boolean; held: TrashEntry[]; parent?: Crumb; onRestore: () => Promise<void>; onPurge: () => void
}) {
  const [busy, setBusy] = useState(false)
  const shown = useRef<HTMLAnchorElement>(null)
  const restoreButton = useRef<HTMLButtonElement>(null)
  // The restore button leaves with the restore; focus goes to where the item went, not to the page.
  useEffect(() => {
    if (restored && (!document.activeElement || document.activeElement === document.body)) shown.current?.focus()
  }, [restored])
  return <>
    <p className="event-kind"><Glyph name={entry.root_type === 'folder' ? 'folder' : entry.kind ?? 'file'} />{type(entry)}</p>
    <h2 className="artifact-name">{restored?.name ?? entry.name}</h2>
    <dl className="facts">
      <div><dt>was in</dt><dd>{where(entry)}</dd></div>
      <div><dt>deleted</dt><dd><Time iso={entry.deleted_at} /></dd></div>
      {entry.root_type === 'folder' && <div><dt>contents</dt><dd>{contents(entry)}</dd></div>}
      {entry.root_type === 'file' && <div><dt>size</dt><dd>{size(entry.size)}</dd></div>}
      {!restored && <div><dt>purges</dt><dd>in {days(entry.purge_at)} days, on <Time iso={entry.purge_at} /></dd></div>}
    </dl>
    {restored ? <div className="artifact-actions" role="status">
      <p>{restoredText(restored, entry.path)}</p>
      <Link ref={shown} className="button" to={restoredUrl(restored)}>show in {placeOf(restored)}</Link>
    </div> : <>
      {parent && <p className="muted">{parent.name} is also in trash. restore it first to put this back where it was.</p>}
      {!!held.length && <p className="muted">
        {held.length === 1 ? `${held[0].name} was` : `${held.length} items were`} deleted from it earlier and {held.length === 1 ? 'is' : 'are'} still in trash.
        restore or delete {held.length === 1 ? 'it' : 'them'} first to delete this permanently.</p>}
      <div className="artifact-actions">
        <button ref={restoreButton} type="button" className="button primary" disabled={!online || busy} onClick={() => {
          setBusy(true)
          onRestore().catch(() => {
            setBusy(false)
            // Disabled while busy, the button lost focus; give it back (an entry that left Trash focuses its note).
            requestAnimationFrame(() => { if (document.activeElement === document.body) restoreButton.current?.focus() })
          })
        }}>{busy ? 'restoring…' : 'restore'}</button>
        <button type="button" className="button danger" aria-haspopup="dialog" disabled={!online || busy || !!held.length} onClick={onPurge}>delete permanently</button>
      </div>
    </>}
  </>
}

function PurgeDialog({ entry, onClose, onPurged }: { entry: TrashEntry; onClose: () => void; onPurged: (gone: boolean) => void }) {
  const client = useQueryClient()
  const online = useArtifactsOnline()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const confirm = useRef<HTMLButtonElement>(null)
  // A failed delete keeps the dialog open; focus returns to its button once it is enabled again.
  useEffect(() => { if (error && !busy) confirm.current?.focus() }, [error, busy])
  return <Dialog open title={`delete ${entry.name} permanently?`} intent="danger" busy={busy} onOpenChange={onClose}
    description={`${entry.root_type === 'folder' ? `${contents(entry)}. ` : ''}this cannot be undone.${entry.root_type === 'folder' || entry.kind === 'html' ? ' published pages keep their own copy.' : ''}`}>
    {(cancel, complete) => <>
      {error && <p className="form-error" role="alert">{error}</p>}
      <div className="actions dialog-actions">{cancel}
        <button ref={confirm} type="button" className="button danger" disabled={busy || !online} onClick={async (event) => {
          // The button is disabled while deleting; focus stays in the dialog, not on the page.
          event.currentTarget.closest<HTMLElement>('[role=dialog]')?.focus()
          setBusy(true)
          setError('')
          try {
            await artifactWrite(client, 'DELETE', `/trash/${encodeURIComponent(entry.id)}`)
            complete(() => onPurged(false))
          } catch (error) {
            if (goneFromTrash(error)) {
              void refreshArtifacts(client)
              complete(() => onPurged(true))
            } else setError(error instanceof UnknownWrite ? 'delete not confirmed. the artifacts service did not answer, and trash was refreshed.' : failure(error))
          } finally { setBusy(false) }
        }}>{busy ? 'deleting…' : 'delete permanently'}</button>
      </div>
    </>}
  </Dialog>
}
